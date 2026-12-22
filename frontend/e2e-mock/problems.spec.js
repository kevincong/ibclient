// What the page shows when something is wrong: refused orders, a backend, TWS or feed that is down,
// delayed quotes, and input the ticket must not send.
import { expect, test } from '@playwright/test'
import { AAPL, GME, OFFLINE, card, checkDesk, fail, health, ok, openDesk, quote, toast } from './backend.js'

const dialog = (page) => page.getByRole('dialog')
test.afterEach(checkDesk)
const ticketOf = (page) => card(page, 'Order ticket')

for (const [what, answer, text] of [
  ['refused', fail(400, 'Order rejected: insufficient margin'), 'Order rejected: insufficient margin'],
  ['invalid', { status: 422, body: { success: false, detail: 'quantity: must be greater than 0', errors: [] } }, 'quantity: must be greater than 0'],
  ['sent while IB is unreachable', fail(503, "TWS has lost its connection to IB's servers"), "TWS has lost its connection to IB's servers"],
  ['timed out', fail(504, 'IBKR did not answer in time'), 'IBKR did not answer in time'],
  ['sent to a backend that is gone', OFFLINE, 'Backend unreachable'],
  ['answered with an error page', { status: 500, body: null }, '500'],
]) {
  test(`an order ${what} shows why and is not sent again`, async ({ page }) => {
    const b = await openDesk(page, { 'POST /orders/market': answer })
    const t = ticketOf(page)
    await t.getByRole('tab', { name: 'Market' }).click()
    await t.getByRole('spinbutton', { name: 'Quantity' }).fill('3')
    await t.locator('button[type=submit]').click()
    await toast(page, text)
    await expect(page.locator('[aria-live="polite"]')).not.toContainText('sent (')
    await expect(t.getByRole('spinbutton', { name: 'Quantity' })).toHaveValue('3') // still there to correct
    await page.waitForTimeout(1500)
    expect(b.sent).toHaveLength(1)
  })
}

test('flatten-all names what it did not close', async ({ page }) => {
  const b = await openDesk(page, {
    'POST /positions/close-all': ok([{ symbol: 'AAPL', status: 'Submitted' }, { symbol: 'GME', status: 'Residual' }]),
  })
  const flatten = async () => {
    await page.getByRole('banner').getByRole('button', { name: 'Flatten all' }).first().click()
    await dialog(page).getByRole('button', { name: 'Flatten all' }).click()
  }
  await flatten()
  await toast(page, 'Flatten-all: 1 not closed: GME (Residual)')
  // a refused close answers 200 with success false
  b.on('POST /positions/close-all', { status: 200, body: { success: false, data: [], detail: 'Failed to close: GME' } })
  await flatten()
  await toast(page, 'Failed to close: GME')
})

test('an algo that will not start says why', async ({ page }) => {
  await openDesk(page, { 'POST /algos/old_idea/start': fail(400, 'Old Idea exited at once: see its log') })
  await card(page, 'Algos').locator('div.rounded-xl').filter({ hasText: 'Old Idea' }).getByRole('button', { name: 'Start' }).click()
  await dialog(page).getByRole('button', { name: 'Start' }).click()
  await toast(page, 'Old Idea exited at once: see its log')
})

test('an option strategy that cannot be priced says why and offers no order', async ({ page }) => {
  await openDesk(page, { 'POST /options/strategy/preview': fail(503, 'No option quotes for AAPL') })
  const panel = card(page, 'Options · AAPL')
  await panel.getByRole('button', { name: 'Build & price' }).click()
  await expect(panel).toContainText('No option quotes for AAPL')
  await expect(panel.getByRole('button', { name: 'Place order' })).toHaveCount(0)
})

// ---- input the ticket must not send

for (const [what, type, fields, why] of [
  ['no quantity', 'Market', { Quantity: '' }, 'Enter a quantity'],
  ['no limit price', 'Limit', { Quantity: '5' }, 'Enter a limit price'],
  ['a buy bracket with its stop above the entry', 'Bracket', { Quantity: '5', 'Entry limit': '200', Stop: '201' }, 'Stop must be below the entry'],
  ['a buy bracket with its target below the entry', 'Bracket', { Quantity: '5', 'Entry limit': '200', Stop: '198', Target: '199' }, 'Target must be above the entry'],
  ['a trail of zero', 'Trail', { Quantity: '5', 'Trail %': '0' }, 'Enter a trail %'],
]) {
  test(`the ticket refuses ${what}`, async ({ page }) => {
    const b = await openDesk(page)
    const t = ticketOf(page)
    await t.getByRole('tab', { name: type, exact: true }).click()
    for (const [label, value] of Object.entries(fields)) await t.getByRole('spinbutton', { name: label }).fill(value)
    const button = t.locator('button[type=submit]')
    await expect(button).toBeDisabled()
    await expect(button).toHaveAttribute('title', new RegExp(why))
    await t.getByRole('spinbutton', { name: 'Quantity' }).press('Enter')
    expect(b.sent).toEqual([])
  })
}

// ---- connection and data

const DOWN = (blocked, over = {}) => health({ market_data: { live: false, competing_since: null, blocked }, ...over })
for (const [what, answer, text] of [
  ['the backend is gone', OFFLINE, "Can't reach the backend"],
  [
    'TWS is down',
    DOWN(['tws'], { ib_connected: false, ib_server_connected: false, mode: null, connect_error: { code: 502, message: 'refused', hint: 'TWS is not running' } }),
    /The backend is not connected to TWS.*IB error 502.*TWS is not running/,
  ],
  ['TWS lost IB', DOWN(['ib_server'], { ib_server_connected: false }), 'TWS has lost its connection to IB'],
  ['another login holds the data', DOWN(['quotes', 'historical']), /Another session is logged in.*live prices are delayed\/frozen; historical data and the scanner are blocked/],
  ['positions are missing their rows', health({ portfolio: { synced: false, missing: ['KO'], missing_s: 12 } }), /TWS holds KO but hasn't sent their portfolio rows \(12 s\)/],
]) {
  test(`the banner says when ${what}`, async ({ page }) => {
    await openDesk(page, { 'GET /health': answer })
    await expect(page.getByRole('banner')).toContainText(text, { timeout: 15_000 }) // a failed read is retried first
  })
}

test('no banner while all is well, and a gap of a moment is not one', async ({ page }) => {
  const b = await openDesk(page, { 'GET /health': health({ portfolio: { synced: false, missing: ['KO'], missing_s: 1 } }) })
  await expect(page.getByRole('banner')).toContainText('PAPER')
  await expect(page.getByRole('alert')).toHaveCount(0)
  expect(b.unplanned).toEqual([])
})

for (const [what, over, text] of [
  ['delayed', { live: false, data_type: 'delayed' }, 'delayed'],
  ['frozen', { live: false, data_type: 'frozen' }, 'frozen'],
  ['missing', { live: false, data_type: 'none', bid: null, ask: null, spread_pct: null }, 'no data'],
  ['too wide', { bid: 199, ask: 201, spread_pct: 0.01 }, 'Spread is 1.00%, wider than the 0.40% the algos will pay'],
]) {
  test(`the ticket flags a quote that is ${what}`, async ({ page }) => {
    await openDesk(page, { 'GET /market/quote/*': (r) => quote(r.last, over) })
    await expect(ticketOf(page)).toContainText(text)
  })
}

test('a market hedge is not offered outside regular hours', async ({ page }) => {
  await openDesk(page, { 'GET /health': health({ session: 'EXT' }) })
  await expect(card(page, 'Protect').getByRole('button', { name: 'Regular hours only' })).toBeDisabled()
})

test('the order book shows a streaming book, then that none is left', async ({ page }) => {
  const b = await openDesk(page, { 'GET /market/depth/active': ok([{ symbol: 'TSLA', age_s: 5, readers: { 'algo:top_trade_rate': 0.4 } }]) })
  const panel = card(page, 'Order book')
  await expect(panel).toContainText('ARCA')
  await expect(panel).toContainText('Top Trade Rate')
  b.on('GET /market/depth/*', fail(404, 'TSLA has no streaming book'))
  b.on('GET /market/depth/active', ok([]))
  await expect(panel).toContainText('No book streaming')
})

// ---- the symbol an order would go to

test('the ticket keeps its symbol when the positions change', async ({ page }) => {
  // An algo's fill or exit must not move the ticket, and its Quick buttons, to another stock.
  const b = await openDesk(page)
  const t = ticketOf(page)
  await t.getByRole('tab', { name: 'Market' }).click()
  await t.getByRole('spinbutton', { name: 'Quantity' }).fill('3')
  const seen = b.reads.filter((p) => p === '/positions/').length
  b.on('GET /positions/', ok([GME, AAPL]))
  await expect(card(page, 'Positions').getByRole('row').nth(1)).toContainText('GME', { timeout: 10_000 })
  expect(b.reads.filter((p) => p === '/positions/').length).toBeGreaterThan(seen)
  await expect(t.locator('button[type=submit]')).toHaveText('Buy 3 AAPL market')
})

test('without positions the ticket opens on the first scanned name, and stays there', async ({ page }) => {
  const b = await openDesk(page, { 'GET /positions/': ok([]) })
  const button = ticketOf(page).locator('button[type=submit]')
  await expect(button).toContainText('TSLA')
  b.on('GET /positions/', ok([GME]))
  await expect(card(page, 'Positions')).toContainText('GME', { timeout: 10_000 })
  await expect(button).toContainText('TSLA')
})
