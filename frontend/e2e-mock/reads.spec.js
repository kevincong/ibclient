// A read that fails must never look like an empty answer: "no positions" says the account is flat, and
// "no stop" invites a second one.
import { expect, test } from '@playwright/test'
import { AAPL, ALGOS, GME, RUNS, card, checkDesk, fail, ok, openDesk, runList } from './backend.js'

test.afterEach(checkDesk)
const DOWN = fail(503, 'IB is not answering')
const AAPL_STOP = { orderId: 43, symbol: 'AAPL', secType: 'STK', action: 'SELL', orderType: 'STP', quantity: 250, filled: 0, remaining: 250, auxPrice: 185, tif: 'GTC', status: 'PreSubmitted', orderRef: 'manual:dashboard' }

test('unread positions are not "no positions"', async ({ page }) => {
  const b = await openDesk(page, { 'GET /positions/': DOWN })
  for (const title of ['Positions', 'Exposure']) {
    await expect(card(page, title)).toContainText("Couldn't read the positions")
    await expect(card(page, title)).toContainText('IB is not answering')
  }
  await expect(page.getByText('No open positions')).toHaveCount(0)
  await expect(page.getByText('No market exposure.')).toHaveCount(0)
  await expect(page.locator('main')).toContainText('USD · — positions')
  await expect(page.locator('main')).not.toContainText('all positions stopped')
  const options = page.locator('section').filter({ has: page.getByRole('heading', { name: /^Options · / }) })
  await options.getByRole('tab', { name: /^Positions/ }).click()
  await expect(options).toContainText("Couldn't read the positions")
  b.on('GET /positions/', ok([])) // read, and really none
  await expect(card(page, 'Positions')).toContainText('No open positions', { timeout: 10_000 })
  await expect(card(page, 'Exposure')).toContainText('No market exposure.')
})

test('unread orders and fills are not "none"', async ({ page }) => {
  await openDesk(page, { 'GET /orders/open': DOWN, 'GET /orders/executions': DOWN })
  const orders = card(page, 'Orders')
  await expect(orders).toContainText("Couldn't read the open orders")
  await orders.getByRole('tab', { name: /^Fills/ }).click()
  await expect(orders).toContainText("Couldn't read the fills")
  await expect(page.locator('main')).toContainText('fills unknown')
})

test('while the open orders are unread no position is called unprotected or offered a stop', async ({ page }) => {
  const b = await openDesk(page, { 'GET /orders/open': DOWN })
  const row = (symbol) => card(page, 'Positions').getByRole('row', { name: new RegExp(`^${symbol}`) })
  await expect(card(page, 'Orders')).toContainText("Couldn't read the open orders")
  for (const symbol of ['AAPL', 'GME']) await expect(row(symbol)).toContainText('Unknown')
  await expect(page.locator('main')).toContainText('stops unknown')
  await expect(page.getByText('no protective stop')).toHaveCount(0)
  await expect(page.getByRole('heading', { name: 'Protect' })).toHaveCount(0)
  b.on('GET /orders/open', ok([AAPL_STOP]))
  await expect(row('AAPL')).toContainText('Stop 185.00', { timeout: 10_000 })
  await expect(row('GME')).toContainText('None') // read now: it really has none
})

test('open orders that stop updating no longer vouch for a stop', async ({ page }) => {
  const b = await openDesk(page, { 'GET /orders/open': ok([AAPL_STOP]), 'GET /algos/': ok([]) })
  const row = (symbol) => card(page, 'Positions').getByRole('row', { name: new RegExp(`^${symbol}`) })
  await expect(row('AAPL')).toContainText('Stop 185.00')
  await expect(card(page, 'Protect')).toContainText('GME')
  b.on('GET /orders/open', DOWN)
  for (const symbol of ['AAPL', 'GME']) await expect(row(symbol)).toContainText('Unknown', { timeout: 15_000 })
  await expect(page.getByRole('heading', { name: 'Protect' })).toHaveCount(0)
  await expect(page.locator('main')).toContainText('stops unknown')
  await expect(card(page, 'Orders')).toContainText('AAPL') // the list itself stays, with its age
  b.on('GET /orders/open', ok([AAPL_STOP]))
  await expect(row('AAPL')).toContainText('Stop 185.00', { timeout: 10_000 })
  await expect(card(page, 'Protect')).toContainText('GME')
})

test('algos that stop updating no longer vouch for who holds a position', async ({ page }) => {
  const b = await openDesk(page, { 'GET /orders/open': ok([AAPL_STOP]), 'GET /algos/': ok([]) })
  const row = (symbol) => card(page, 'Positions').getByRole('row', { name: new RegExp(`^${symbol}`) })
  await expect(card(page, 'Protect')).toContainText('GME')
  b.on('GET /algos/', DOWN)
  await expect(row('GME')).toContainText('Unknown', { timeout: 15_000 })
  await expect(row('AAPL')).toContainText('Stop 185.00') // its stop is read, whoever holds it
  await expect(page.getByRole('heading', { name: 'Protect' })).toHaveCount(0)
})

test('while the algos are unread a position without a stop is not taken for a manual one', async ({ page }) => {
  const b = await openDesk(page, { 'GET /algos/': DOWN, 'GET /orders/open': ok([]) })
  await expect(card(page, 'Algos')).toContainText('Algo status unavailable')
  await expect(card(page, 'Positions').getByRole('row', { name: /^GME/ })).toContainText('Unknown')
  await expect(page.getByRole('heading', { name: 'Protect' })).toHaveCount(0)
  b.on('GET /algos/', ok([]))
  await expect(card(page, 'Protect')).toContainText('GME', { timeout: 10_000 })
})

test('positions that stop updating say since when, and stay on screen', async ({ page }) => {
  const b = await openDesk(page)
  const positions = card(page, 'Positions')
  await expect(positions).toContainText('GME')
  b.on('GET /positions/', DOWN)
  await expect(positions.getByRole('status')).toHaveText(/The positions can't be read \(IB is not answering\): shown as of \d\d:\d\d:\d\d ET\./, { timeout: 15_000 })
  await expect(positions).toContainText('GME')
  b.on('GET /positions/', ok([AAPL, GME]))
  await expect(positions.getByRole('status')).toHaveCount(0, { timeout: 10_000 })
})

test('the risk to stops says how many positions have none by design', async ({ page }) => {
  const algos = ALGOS.map((a) => (a.owned.GME ? { ...a, protection: { GME: { expected: false, status: 'none', shares: 40, covered: 0, orders: [] } } } : a))
  await openDesk(page, { 'GET /positions/': ok([GME]), 'GET /orders/open': ok([]), 'GET /algos/': ok(algos) })
  await expect(card(page, 'Positions')).toContainText('No stop (by design)')
  await expect(page.locator('main')).toContainText('1 without a stop by design')
  await expect(page.locator('main')).not.toContainText('all positions stopped')
})

test("the scorecard says how TWS's figure fits its total", async ({ page }) => {
  const row = { algo: 'top_trade_rate', trades: 2, net: -7, fees: 2, all_trades: 2, all_net: -7, all_fees: 2, by_hand: 0, excluded: 0, dropped: [], open: [], expectation: null, checks: [{ status: 'OUTSIDE', text: 'real net per trade' }, { status: 'OUTSIDE', text: 'worst real trade' }] }
  const day = { day: '2026-12-21', days: ['2026-12-18', '2026-12-21'], upto: ['2026-12-18', '2026-12-21'], rows: [row] }
  const account = { at: '2026-12-21T17:07:00-05:00', later: 2, base: 'CAD', daily: -14, daily_usd: -10, closed_usd: -8, rest_usd: -2 }
  const b = await openDesk(page, { 'GET /backtests/scorecard': ok({ ...day, account }) })
  const scorecard = card(page, 'Paper scorecard')
  await expect(scorecard).toContainText(/TWS showed .CA\$14\.00 for the day at 17:07 \(before 2 later fills\), .\$10\.00 in USD: closed trades .\$8\.00 \(test and manual ones too\), the rest, mostly open positions, .\$2\.00\./)
  await expect(scorecard).toContainText(/Outside its expectation: [^,]+\.$/) // named once, though two of its checks are outside
  b.on('GET /backtests/scorecard', ok({ ...day, day: '2026-12-18', account: null })) // saved before it was kept
  await scorecard.getByRole('combobox').selectOption('2026-12-18')
  await expect(scorecard).toContainText('2 saved day(s) to 2026-12-18')
  await expect(scorecard).not.toContainText('TWS showed')
})

test("the agent's decisions: what it read, what it said and why, what it cost", async ({ page }) => {
  const row = (id, over) => ({
    id, time: '2026-12-23T13:17:32-05:00', kind: 'news', symbol: 'KBH', title: 'KB HOME: financial results', said: 'passed', reason: 'Orders fell 24%.', direction: 'down', chance: 0.56,
    days: 3, refused: [], result: null, ended: null, first_look: 'New results.', cost_usd: 0.0192, ...over,
  })
  const rows = [
    row('5', { symbol: 'CSCO', kind: 'review', title: null, said: 'kept', reason: 'Nothing changed.', direction: null, chance: null, days: null, first_look: null }),
    row('4', { symbol: 'CSCO', title: 'Cisco raises its outlook', said: 'opened', reason: 'A big raise.', direction: 'up', chance: 0.83, result: { shares: 12, average_price: 130.87, stop: 122.67, close_by: '2026-12-31' } }),
    row('7', { symbol: 'MU', title: 'Micron: financial results', said: 'called', chance: 0.6, days: 0, result: { ok: true, shares: -3, average_price: 301.5, stop: 330.1, close_by: '2026-12-24' } }),
    row('8', { symbol: 'NKE', title: 'Nike: financial results', said: 'called', chance: 0.6, days: 0, refused: ['NKE is held already.'], result: { ok: false } }),
    row('3', { ended: { stock: -0.031, market: 0.004 } }),
    row('2', { symbol: 'NRG', title: 'NRG: other events', chance: 0.5, refused: ["NRG can't be sold short today."] }),
    row('6', { symbol: 'VST', title: 'Vistra Corp.: other events', said: 'waiting', reason: 'New auction results.', direction: null, chance: null, days: null }),
    row('1', { symbol: 'GSK', title: 'GSK plc: news', said: 'routine', reason: 'Shares for an employee.', direction: null, chance: null, days: null }),
  ]
  const day = { day: '2026-12-23', days: ['2026-12-22', '2026-12-23'], rows, looked_at: 216, tradable: 78, cost_usd: 1.3065 }
  const b = await openDesk(page, { 'GET /agents/decisions': ok(day) })
  const agent = card(page, 'Agent decisions')
  const line = (symbol, text) => agent.getByRole('listitem').filter({ hasText: symbol }).filter({ hasText: text })
  await expect(agent).toContainText('Filings looked at: 216, of stocks it may trade: 78. Routine 1, passed 2, opened 2. Claude cost $1.31.')
  await expect(agent.getByRole('listitem')).toHaveCount(7) // all but the routine one
  await expect(line('CSCO', 'Cisco raises its outlook')).toContainText('12 bought @ 130.87, stop 122.67, until 2026-12-31')
  await expect(line('CSCO', 'The daily look at the position')).toContainText('Kept')
  await expect(line('MU', 'Micron')).toContainText(/Takes a side.*down 60% · to the next close.*3 sold short @ 301\.50, stop 330\.10/)
  await expect(line('NKE', 'Nike')).toContainText(/Takes a side.*Refused: NKE is held already\./)
  await expect(line('KBH', 'KB HOME')).toContainText(/Passed.*down 56% · 3 days.*.3\.50% next to SPY.*Orders fell 24%\..*1\.9¢/)
  await expect(line('NRG', 'other events')).toContainText(/no view · 3 days.*Refused: NRG can't be sold short today\./)
  await expect(agent).not.toContainText('First look:')
  await line('KBH', 'KB HOME').getByRole('button', { name: /Orders fell/ }).click()
  await expect(agent).toContainText('First look: New results.')
  await agent.getByRole('tab', { name: 'Trades' }).click()
  await expect(agent.getByRole('listitem')).toHaveCount(3)
  await agent.getByRole('tab', { name: 'All' }).click()
  await expect(line('GSK', 'Shares for an employee')).toContainText('Routine')
  b.on('GET /agents/decisions', ok({ ...day, day: '2026-12-22', rows: [row('0', { symbol: 'KTOS', said: null, reason: 'failed: Claude API error', chance: null })] }))
  await agent.getByRole('combobox').selectOption('2026-12-22')
  await expect(line('KTOS', 'failed: Claude API error')).toContainText('No decision')
  await expect.poll(() => b.reads).toContain('/agents/decisions?day=2026-12-22')
})

test('without any the agent has no card, and an unread one says so', async ({ page }) => {
  const b = await openDesk(page)
  await expect(card(page, 'Paper scorecard')).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Agent decisions' })).toHaveCount(0)
  b.on('GET /agents/decisions', DOWN)
  await page.reload()
  await expect(card(page, 'Agent decisions')).toContainText('IB is not answering', { timeout: 20_000 })
})

// ---- what the page reads only when asked to

test('an algo log: its lines by kind, a symbol in it, and since when it can no longer be read', async ({ page }) => {
  const line = (time, kind, symbol, text) => ({ time, kind, symbol, text })
  const lines = [
    line('2026-12-21 09:31:00', 'info', null, 'watching TSLA NVDA'),
    line('2026-12-21 09:32:00', 'fill', 'NVDA', '[NVDA] filled 5 @ 200.00'),
    line('2026-12-21 09:33:00', 'error', null, 'positions error: timeout'),
  ]
  const algo = { ...ALGOS[1], key: 'orb', title: 'Orb', last_run: { file: 'orb_1.log', started: '2026-12-21T09:30:00-05:00', updated: '2026-12-21T09:33:00-05:00', counts: { error: 1 } } }
  const b = await openDesk(page, { 'GET /algos/': ok([algo]), 'GET /algos/orb/log': ok({ key: 'orb', file: 'orb_1.log', lines }) })
  await page.getByRole('button', { name: 'Orb log' }).click()
  const log = page.getByRole('complementary')
  await expect(log).toContainText('filled 5 @ 200.00')
  await expect(log).not.toContainText('watching TSLA')
  await log.getByRole('tab', { name: 'Errors' }).click()
  await expect(log).toContainText('positions error: timeout')
  await expect(log).not.toContainText('filled 5')
  await log.getByRole('tab', { name: 'All' }).click()
  await expect(log).toContainText('watching TSLA')
  b.on('GET /algos/orb/log', DOWN) // it runs, so its log is read again every 3 s
  await expect(log.getByRole('status')).toHaveText(/The log can't be read \(IB is not answering\): shown as of \d\d:\d\d:\d\d ET\./, { timeout: 15_000 })
  await log.getByRole('button', { name: '[NVDA]' }).click()
  await expect(card(page, 'Order ticket')).toContainText('NVDA')
  expect(b.reads).toContain('/algos/orb/log?lines=400')
})

test('another scan: its own names, asked with the filters the algos are tested on', async ({ page }) => {
  const b = await openDesk(page, { 'GET /watchlist/scan/HIGH_OPEN_GAP': ok({ code: 'HIGH_OPEN_GAP', symbols: ['MP', 'USAR'] }) })
  const list = card(page, 'Watchlist')
  await expect(list).toContainText('TSLA')
  await list.getByRole('combobox').selectOption({ label: 'Gap up' })
  await expect(list).toContainText('USAR')
  await expect(list).not.toContainText('TSLA')
  expect(b.reads).toContain('/watchlist/scan/HIGH_OPEN_GAP?price_above=5&avg_volume_above=1000000&market_cap_above_m=1000')
})

test('a trade of a backtest on the bars around it', async ({ page }) => {
  const at = (minute) => Date.parse('2026-12-01T10:00:00-05:00') / 1000 + 60 * minute
  const bars = Array.from({ length: 91 }, (_, i) => [at(i - 30), 200, 201.5, 199.5, 200 + i / 90, 1000])
  const b = await openDesk(page, { 'GET /backtests/': runList([RUNS.bt_trade]), 'GET /backtests/bt_trade': ok(RUNS.bt_trade), 'GET /backtests/bars/AAPL': ok({ symbol: 'AAPL', bars }) })
  await expect(card(page, 'Backtests').getByRole('img', { name: 'AAPL price around the long trade: entry 200.00, exit 201.00' })).toBeVisible()
  expect(b.reads).toContain('/backtests/bars/AAPL?start=2026-12-01T14:30:00.000Z&end=2026-12-01T16:00:00.000Z') // half an hour either side
})
