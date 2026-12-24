// Every route the page uses, answered with a refusal. An action says why, and not that it went through; a read
// says why or shows a dash, never something that looks like an answer. No route can be left out:
// backend/tests/test_dashboard_requests.py compares the names below with the backend's own list.
import { expect, test } from '@playwright/test'
import { ALGOS, CREDIT, RUNS, card, checkDesk, fail, ok, openDesk, runList } from './backend.js'

test.afterEach(checkDesk)
const WHY = 'IB says no, for a reason'

const click = (scope, name) => scope.getByRole('button', { name, exact: true }).click()
const confirm = (page, name) => click(page.getByRole('dialog'), name)
async function ticket(page, type, fields) {
  const t = card(page, 'Order ticket')
  await t.getByRole('tab', { name: type, exact: true }).click()
  for (const [label, value] of Object.entries(fields)) await t.getByRole('spinbutton', { name: label }).fill(String(value))
  await t.locator('button[type=submit]').click()
}
const algo = (page, title) => card(page, 'Algos').locator('div.rounded-xl').filter({ has: page.getByRole('heading', { name: title }) })
const options = (page) => card(page, 'Options · AAPL')

// ---- what changes something: what to click, and what must not show up then
const ACTIONS = {
  'POST /orders/market': (page) => ticket(page, 'Market', { Quantity: 3 }),
  'POST /orders/limit': (page) => ticket(page, 'Limit', { Quantity: 3, Limit: 200 }),
  'POST /orders/stop': (page) => ticket(page, 'Stop', { Quantity: 3, Stop: 190 }),
  'POST /orders/trailing-stop': (page) => ticket(page, 'Trail', { Quantity: 3, 'Trail %': 2 }),
  'POST /orders/bracket': (page) => ticket(page, 'Bracket', { Quantity: 3, 'Entry limit': 200, Stop: 198 }),
  'POST /orders/quick': (page) => click(card(page, 'Order ticket'), 'Buy'),
  'POST /orders/cancel/41': (page) => click(page, 'Cancel order 41'),
  'POST /orders/cancel-all': async (page) => {
    await page.getByRole('banner').getByRole('button', { name: 'Cancel all orders' }).first().click()
    await confirm(page, 'Cancel all orders')
  },
  'POST /positions/close-all': async (page) => {
    await page.getByRole('banner').getByRole('button', { name: 'Flatten all' }).first().click()
    await confirm(page, 'Flatten all')
  },
  'POST /positions/close/AAPL': async (page) => {
    await click(card(page, 'Positions').getByRole('row', { name: /^AAPL/ }), 'Close')
    await confirm(page, 'Close position')
  },
  'POST /algos/top_trade_rate/start': async (page) => {
    await click(algo(page, 'Top Trade Rate'), 'Start')
    await confirm(page, 'Start')
  },
  'POST /algos/gap_continuation/stop': async (page) => {
    await click(algo(page, 'Gap Continuation'), 'Stop')
    await confirm(page, 'Stop')
  },
  'POST /backtests/run': async (page) => {
    await click(card(page, 'Backtests'), 'New backtest')
    await confirm(page, 'Run backtest')
  },
  'POST /backtests/bt_running/stop': async (page) => {
    await card(page, 'Backtests').getByRole('list', { name: 'Backtests, newest first' }).getByRole('button').nth(1).click()
    await click(card(page, 'Backtests'), 'Stop')
  },
  'DELETE /backtests/bt_empty': async (page) => {
    await click(card(page, 'Backtests'), 'Delete this backtest')
    await confirm(page, 'Delete')
  },
  'POST /options/strategy/preview': (page) => click(options(page), 'Build & price'),
  'POST /options/order/preview': async (page) => {
    await options(page).getByRole('tab', { name: 'Chain' }).click()
    await click(options(page), '5.25')
    await click(options(page), 'Price legs')
  },
  'POST /options/order': async (page) => {
    await options(page).getByRole('combobox', { name: 'Strategy' }).selectOption(CREDIT.strategy)
    await click(options(page), 'Build & price')
    await click(options(page), 'Place order')
    await confirm(page, 'Send order')
  },
  'POST /options/positions/close/7001': async (page) => {
    await options(page).getByRole('tab', { name: /^Positions/ }).click()
    await click(options(page), 'Close')
    await confirm(page, 'Close position')
  },
}
for (const [route, act] of Object.entries(ACTIONS))
  test(`${route} refused: says why`, async ({ page }) => {
    const b = await openDesk(page, { [route]: fail(400, WHY) })
    await act(page)
    await expect(page.getByText(WHY).first()).toBeVisible()
    await expect(page.locator('[aria-live="polite"]')).not.toContainText(/\b(sent|started|stopping|stopped|flattening|deleted|Closing at)\b/i)
    await expect(options(page).getByRole('button', { name: 'Place order' })).toHaveCount(route === 'POST /options/order' ? 1 : 0) // a price it can't show isn't offered
    expect(b.sent.filter((r) => `${r.method} ${r.path}` === route)).toHaveLength(1)
  })

// ---- what the page reads: the card, what it says instead of an answer, and what must be open for it to ask
const chain = (page) => options(page).getByRole('tab', { name: 'Chain' }).click()
const READS = {
  'GET /health': ['banner', "Can't reach the backend"],
  'GET /account/profile': ['main', 'Net liquidation—'],
  'GET /account/pnl': ['main', 'Day P&L—'],
  'GET /positions/': ['Positions', "Couldn't read the positions"],
  'GET /orders/open': ['Orders', "Couldn't read the open orders"],
  'GET /orders/executions': ['Orders', "Couldn't read the fills", (page) => card(page, 'Orders').getByRole('tab', { name: /^Fills/ }).click()],
  'GET /algos/': ['Algos', 'Algo status unavailable'],
  'GET /algos/top_trade_rate/log': ['Algos', "Couldn't read the log", (page) => click(page, 'Top Trade Rate log')],
  'GET /agents/decisions': ['Agent decisions', 'Agent decisions unavailable'],
  'GET /watchlist/top-trade-rate': ['Watchlist', WHY],
  'GET /watchlist/scan/HIGH_OPEN_GAP': ['Watchlist', WHY, (page) => card(page, 'Watchlist').getByRole('combobox').selectOption({ label: 'Gap up' })],
  'GET /market/quote/AAPL': ['Order ticket', 'no quote'],
  'GET /market/history/AAPL': ['main', `No bars: ${WHY}`],
  'GET /market/depth/active': ['Order book', 'Order books unavailable'],
  'GET /market/depth/TSLA': ['Order book', 'TSLA: book gone'],
  'GET /positions/hedge/AAPL': ['Protect', `Couldn't price hedges: ${WHY}`],
  'GET /options/regime/AAPL': ['Options · AAPL', `No regime analysis: ${WHY}`],
  'GET /options/strategies': ['Options · AAPL', `The other strategies can't be read: ${WHY}`],
  'GET /options/chain/AAPL': ['Options · AAPL', 'No option chain', chain],
  'GET /options/quotes/AAPL': ['Options · AAPL', `No quotes: ${WHY}`, chain],
  'GET /backtests/': ['Backtests', 'Backtests unavailable'],
  'GET /backtests/bt_empty': ['Backtests', 'Backtest unavailable'],
  'GET /backtests/bars/AAPL': ['Backtests', 'No bars for AAPL'],
  'GET /backtests/scorecard': ['Paper scorecard', 'Scorecard unavailable'],
}
const DASH = ['GET /health', 'GET /account/profile', 'GET /account/pnl', 'GET /market/quote/AAPL'] // no room for the reason there
/** What a read needs around it: an algo with a log, a streaming book, a backtest with a trade. */
const AROUND = {
  'GET /algos/top_trade_rate/log': { 'GET /algos/': ok([{ ...ALGOS[0], last_run: { file: 'top_trade_rate_1.log', started: '2026-12-21T09:30:00-05:00', updated: '2026-12-21T09:31:00-05:00', counts: {} } }]) },
  'GET /market/depth/TSLA': { 'GET /market/depth/active': ok([{ symbol: 'TSLA', age_s: 5, readers: {} }]) },
  'GET /backtests/bars/AAPL': { 'GET /backtests/': runList([RUNS.bt_trade]), 'GET /backtests/bt_trade': ok(RUNS.bt_trade) },
}
for (const [route, [where, says, open]] of Object.entries(READS))
  test(`${route} refused: the page doesn't pass it off as an answer`, async ({ page }) => {
    await openDesk(page, { ...AROUND[route], [route]: fail(503, WHY) })
    await open?.(page)
    const place = where === 'banner' ? page.getByRole('banner') : where === 'main' ? page.locator('main') : card(page, where)
    await expect(place).toContainText(says, { timeout: 15_000 }) // some reads are tried three times first
    if (!DASH.includes(route)) await expect(place).toContainText(WHY)
  })
