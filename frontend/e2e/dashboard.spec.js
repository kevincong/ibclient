// The dashboard against the live backend: every card renders and asks the backend
// successfully. Read-only unless E2E_ORDERS=1 (paper only, guarded). docs/full-check.md.
import { expect, test } from '@playwright/test'
import { PEEK, settle } from './ended.js'

const BACKEND = process.env.BACKEND_URL || 'http://localhost:8000'

/** The backend path (+ query) a page request asks for, or null for any other request. The page
 * calls the backend through the dev server's /api proxy (vite.config.js), or BACKEND directly
 * when VITE_API_BASE_URL says so: both count, so the read-only check can't miss either. */
function apiPath(url) {
  const u = new URL(url)
  if (url.startsWith(BACKEND)) return u.pathname + u.search
  return u.pathname.startsWith('/api/') ? u.pathname.slice(4) + u.search : null
}
// Console messages that are not the dashboard's fault (third-party widgets, React dev hints).
const IGNORED_CONSOLE = [/Download the React DevTools/i, /tradingview/i]
// POSTs that change nothing (previews price an order without placing it).
const READ_ONLY_POSTS = ['/options/strategy/preview', '/options/order/preview']

/** Console errors and backend responses >= 400 seen while the page is open.
 *
 * One 404 is the backend's documented answer, not a failure: the order book card's peek of a
 * book that ended between the card's /market/depth/active poll (2 s) and its next peek (1 s), as
 * when the Book Recorder rotates its symbol (every 5 min) or top trade rate moves its line to
 * another name (its turns last about a minute) in the regular session. Such a 404 (and the
 * browser's console line for it) is set aside in `ended` and
 * accepted by `settle` only if an EARLIER /market/depth/active answer on this page listed that
 * symbol; a peek of a book the page was never told about stays a failure. */
function watch(page) {
  const seen = { console: [], failed: [], posts: [], ended: [], actives: [] }
  page.on('console', (m) => {
    if (m.type() !== 'error' || IGNORED_CONSOLE.some((rx) => rx.test(m.text()))) return
    const path = m.location()?.url ? apiPath(m.location().url) : null
    if (path !== null && PEEK.test(path) && /status of 404/.test(m.text())) seen.ended.push({ console: m.text(), path })
    else seen.console.push(m.text())
  })
  page.on('pageerror', (e) => seen.console.push(String(e)))
  page.on('response', (r) => {
    const path = apiPath(r.url())
    if (path === null) return
    if (path.split('?')[0] === '/market/depth/active' && r.status() === 200) {
      seen.actives.push(r.json().then((j) => (j.data ?? []).map((b) => b.symbol), () => []))
    }
    const peek = path.match(PEEK)
    if (peek && r.status() === 404) {
      seen.ended.push({ failed: `404 GET ${r.url()}`, path, symbol: decodeURIComponent(peek[1]), after: seen.actives.length })
    } else if (r.status() >= 400) seen.failed.push(`${r.status()} ${r.request().method()} ${r.url()}`)
  })
  page.on('request', (r) => {
    const path = apiPath(r.url())?.split('?')[0]
    if (path != null && r.method() !== 'GET' && !READ_ONLY_POSTS.includes(path)) seen.posts.push(`${r.method()} ${path}`)
  })
  return seen
}

/** Wait for the next backend answer whose path matches ``rx``; returns it. */
function answer(page, rx) {
  return page.waitForResponse((r) => {
    const path = apiPath(r.url())
    return path !== null && rx.test(path)
  })
}

async function open(page) {
  await page.goto('/')
  await expect(page.getByText('Net liquidation')).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Watchlist' })).toBeVisible()
}

let seen
test.beforeEach(async ({ page }) => {
  seen = watch(page)
  await open(page)
})

test.afterEach(async () => {
  // Read-only tests send nothing but GETs; every one of them answered (a book that ended aside).
  await settle(seen)
  expect(seen.console, 'console errors').toEqual([])
  expect(seen.failed, 'backend calls that failed').toEqual([])
  if (!process.env.E2E_ORDERS) expect(seen.posts, 'requests that change something').toEqual([])
})

test('loads with every card and the mode /health reports', async ({ page, request }) => {
  const health = await (await request.get(`${BACKEND}/health`)).json()
  const banner = page.getByRole('banner')
  await expect(banner).toContainText(health.mode === 'paper_trading' ? 'PAPER' : 'LIVE')
  for (const name of ['Order ticket', 'Positions', 'Orders', 'Exposure', 'Algos', 'Paper scorecard', 'Backtests']) {
    await expect(page.getByRole('heading', { name, exact: true })).toBeVisible()
  }
  await expect(page.getByRole('heading', { name: /^Options · / })).toBeVisible()
  await page.waitForTimeout(5_000) // a polling round of every card
})

test('the IB requests indicator carries the backend session counts', async ({ page, request }) => {
  await open(page)
  const health = await (await request.get(`${BACKEND}/health`)).json()
  test.skip(!health.ib_runtime, 'backend has no ib_runtime (not connected yet)')
  const dot = page.getByText('IB requests', { exact: true })
  await expect(dot).toBeVisible()
  const title = await dot.getAttribute('title')
  expect(title).toMatch(/^IB requests since \d\d:\d\d:\d\d ET\nopened \d+, answered \d+/)
})

test('every scan in the picker answers', async ({ page }) => {
  const picker = page.getByRole('combobox', { name: 'Scan' })
  const labels = await picker.locator('option').allTextContents()
  expect(labels.length).toBeGreaterThan(3)
  for (const label of [...labels.slice(1), labels[0]]) {
    const got = answer(page, /^\/watchlist\//)
    await picker.selectOption({ label })
    expect((await got).status(), label).toBe(200)
  }
})

test('symbol lookup moves the chart, ticket and options to the symbol', async ({ page }) => {
  const box = page.getByRole('textbox', { name: 'Look up symbol' })
  await box.fill('SPY')
  await box.press('Enter')
  await expect(page.getByRole('heading', { name: 'SPY', exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Options · SPY' })).toBeVisible()
  await expect(page.getByRole('button', { name: /^Buy SPY / })).toBeVisible()
})

test('every chart interval loads bars', async ({ page }) => {
  // The same intervals the chart offers (src/lib/chart.js), so each answer is matched to
  // its own bar size, not to the 1m chart's polling of the interval before it.
  const { INTERVALS } = await import('../src/lib/chart.js')
  const group = page.getByRole('group', { name: 'Interval' })
  for (const i of [...INTERVALS.slice(1), INTERVALS[0]]) {
    // the first interval is still cached from the page load: nothing to wait for
    const got =
      i === INTERVALS[0]
        ? null
        : page.waitForResponse(
            (r) => apiPath(r.url())?.startsWith('/market/history/') && new URL(r.url()).searchParams.get('bar_size') === i.barSize,
          )
    const button = group.getByRole('button', { name: i.label, exact: true })
    await button.click()
    await expect(button).toHaveAttribute('aria-pressed', 'true')
    if (got) {
      const r = await got
      expect(r.status(), `${i.label}: ${r.status()} ${r.url()}`).toBe(200)
    }
  }
})

test('option strategy preview shows its legs and risk', async ({ page }) => {
  // Pick a symbol first: until the positions arrive the desk may still move to its opening symbol,
  // and the options panel drops a preview built for another one.
  await page.getByRole('textbox', { name: 'Look up symbol' }).fill('SPY')
  await page.getByRole('textbox', { name: 'Look up symbol' }).press('Enter')
  await expect(page.getByRole('heading', { name: 'Options · SPY' })).toBeVisible()
  const got = answer(page, /^\/options\/strategy\/preview/)
  await page.getByRole('button', { name: 'Build & price' }).click()
  const res = await got
  expect(res.status()).toBe(200)
  const preview = (await res.json()).data
  await expect(page.getByRole('heading', { name: / × \d+$/ })).toBeVisible() // the legs
  if (preview.risk) {
    for (const label of ['Max profit', 'Max loss', 'Breakeven']) await expect(page.getByText(label, { exact: true }).first()).toBeVisible()
  } else {
    // no two-sided quotes (e.g. outside regular hours): the panel says so instead
    await expect(page.getByText('No risk profile without two-sided quotes on every leg.')).toBeVisible()
  }
})

test('option chain and positions tabs load', async ({ page }) => {
  const chain = answer(page, /^\/options\/(chain|quotes)\//)
  await page.getByRole('tab', { name: 'Chain' }).click()
  expect((await chain).status()).toBe(200)
  await page.getByRole('tab', { name: 'Positions', exact: true }).click()
  await expect(page.getByRole('tab', { name: 'Positions', exact: true })).toHaveAttribute('aria-selected', 'true')
})

const card = (page, title) => page.locator('section').filter({ has: page.getByRole('heading', { name: title, level: 2 }) }).last()

test('an algo log opens, filters and closes', async ({ page }) => {
  const got = answer(page, /^\/algos\/top_trade_rate\/log/)
  await page.getByRole('button', { name: 'Top Trade Rate log' }).click()
  expect((await got).status()).toBe(200)
  await card(page, 'Algos').getByRole('tab', { name: 'All', exact: true }).click()
  await page.getByRole('button', { name: 'Close log' }).click()
  await expect(page.getByRole('button', { name: 'Close log' })).toHaveCount(0)
})

for (const [title, path] of [['Paper scorecard', '/backtests/scorecard'], ['Agent decisions', '/agents/decisions']])
  test(`${title} switches days`, async ({ page, request }) => {
    const { days } = (await (await request.get(BACKEND + path)).json()).data
    test.skip(days.length < 2, 'fewer than two saved days') // the agent's card shows from its first decision on
    const day = card(page, title).getByRole('combobox', { name: 'Day' })
    await expect(day.locator('option')).toHaveCount(days.length)
    const other = await day.locator('option').nth(1).textContent()
    const got = answer(page, new RegExp(`^${path}`))
    await day.selectOption(other)
    expect((await got).status()).toBe(200)
    await expect(day).toHaveValue(other)
  })

test('the new-backtest form opens and closes without running', async ({ page }) => {
  await page.getByRole('button', { name: 'New backtest' }).click()
  const form = page.getByRole('dialog')
  await expect(form.getByRole('button', { name: /^Run (backtest|sweep)$/ })).toBeVisible()
  await form.getByRole('button', { name: 'Cancel' }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
})

test('another backtest run opens', async ({ page, request }) => {
  // The newest run is open on load: open the second one, which asks the backend.
  // count() doesn't wait: ask the backend how many there are, then wait for the list to show them
  const listed = (await (await request.get(`${BACKEND}/backtests/`)).json()).data.runs
  test.skip(listed.length < 2, 'fewer than two backtest results')
  const runs = page.getByRole('list', { name: 'Backtests, newest first' }).getByRole('button')
  await expect(runs.nth(1)).toBeVisible()
  const got = answer(page, /^\/backtests\/(?!scorecard)[^/]+$/)
  await runs.nth(1).click()
  expect((await got).status()).toBe(200)
})

// ---- paper orders (E2E_ORDERS=1): a far limit from the ticket, cancelled from its row ----

const SYMBOL = process.env.E2E_SYMBOL || 'T'

test('a far paper limit from the ticket shows up and cancels', async ({ page, request }) => {
  test.skip(!process.env.E2E_ORDERS, 'set E2E_ORDERS=1 to place paper orders')
  const health = await (await request.get(`${BACKEND}/health`)).json()
  const algos = (await (await request.get(`${BACKEND}/algos/`)).json()).data
  const held = (await (await request.get(`${BACKEND}/positions/`)).json()).data.map((p) => p.symbol)
  const owned = algos.flatMap((a) => Object.keys(a.owned || {}))
  // Refuse anything but a paper (DU) account in regular hours on a symbol nobody holds.
  expect(health.mode, 'paper only').toBe('paper_trading')
  expect(health.accounts.every((a) => a.startsWith('DU')), 'paper (DU) account only').toBe(true)
  expect(health.session, 'regular hours only (outside them the ticket routes elsewhere)').toBe('RTH')
  expect(held.concat(owned), `${SYMBOL} must be nobody's`).not.toContain(SYMBOL)

  const box = page.getByRole('textbox', { name: 'Look up symbol' })
  await box.fill(SYMBOL)
  await box.press('Enter')
  await expect(page.getByRole('heading', { name: SYMBOL, exact: true })).toBeVisible()
  const quote = (await (await request.get(`${BACKEND}/market/quote/${SYMBOL}`)).json()).data
  const far = (Math.floor(quote.bid * 0.9 * 100) / 100).toFixed(2)
  await page.getByRole('tab', { name: 'Buy', exact: true }).click()
  await page.getByRole('tab', { name: 'Limit', exact: true }).click()
  await page.getByRole('spinbutton', { name: 'Quantity' }).fill('1')
  await page.getByRole('spinbutton', { name: 'Limit' }).fill(far)
  const placed = answer(page, /^\/orders\/limit/)
  // The ticket's button reads side, quantity, symbol and type: "Buy 1 T limit".
  await page.getByRole('button', { name: `Buy 1 ${SYMBOL} limit`, exact: true }).click()
  const res = await placed
  expect(res.status()).toBe(200)
  const orderId = (await res.json()).data.orderId
  try {
    await page.getByRole('tab', { name: /^Working/ }).click()
    const cancel = page.getByRole('button', { name: `Cancel order ${orderId}` })
    await expect(cancel).toBeVisible()
    await cancel.click()
    await expect(cancel).toHaveCount(0, { timeout: 20_000 })
  } finally {
    // Whatever failed above: no working order of ours stays behind.
    await request.post(`${BACKEND}/orders/cancel/${orderId}`, { headers: { 'X-Order-Ref': 'manual:dashboard' } })
  }
  const open = (await (await request.get(`${BACKEND}/orders/open`)).json()).data
  expect(open.filter((o) => o.orderId === orderId)).toEqual([])
})
