// A read that fails must never look like an empty answer: "no positions" says the account is flat, and
// "no stop" invites a second one.
import { expect, test } from '@playwright/test'
import { AAPL, ALGOS, GME, RUNS, card, checkDesk, fail, health, ok, openDesk, runList } from './backend.js'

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

test("the calendar's today is live: shown below at once, with what each algo still holds", async ({ page }) => {
  const algos = [{ algo: 'top_trade_rate', trades: 2, net: -12, fees: 4, open: 3, open_net: 7.5 }]
  const today = { day: '2026-12-22', live: true, trades: 2, net: -12, fees: 4, open: 3, open_net: 7.5, algos, account: null, incomplete: false }
  await openDesk(page, { 'GET /backtests/calendar': ok({ days: [today], holidays: [] }) })
  const calendar = card(page, 'Performance calendar')
  await expect(calendar).toContainText('22live')
  await expect(calendar).toContainText('open +$7.50')
  await expect(calendar).toContainText('3 open +$7.50')
  await calendar.getByRole('button', { name: /^December 22/ }).click()
  await expect(calendar).not.toContainText('3 open')
})

test("the calendar's today matches TWS's figure for the day", async ({ page }) => {
  const account = { at: '2026-12-22T11:04:00-05:00', later: 0, base: 'CAD', daily: -8.82, daily_usd: -6.13, closed_usd: -85, rest_usd: 78.87, value_usd: 167000 }
  const algos = [{ algo: 'top_trade_rate', trades: 11, net: -77.18, fees: 22, open: 4, open_net: 32.39 }]
  const today = { day: '2026-12-22', live: true, trades: 11, net: -77.18, fees: 22, open: 4, open_net: 32.39, algos, account, incomplete: false }
  await openDesk(page, { 'GET /backtests/calendar': ok({ days: [today], holidays: [] }) })
  const calendar = card(page, 'Performance calendar')
  await expect(calendar.getByRole('button', { name: /^December 22: −\$6\.13/ })).toBeVisible()
  await expect(calendar).toContainText('closed trades −$77.18')
  await expect(calendar).toContainText('TWS showed −CA$8.82')
})

test('the performance calendar: a month of days, its totals, a day opened, the month before', async ({ page }) => {
  const day = (d, net, over = {}) => ({ day: d, net, trades: net ? 2 : 0, fees: net ? 4 : 0, algos: net ? [{ algo: 'top_trade_rate', trades: 2, net, fees: 4 }] : [], account: null, incomplete: false, ...over })
  const account = { at: '2026-12-22T17:07:00-05:00', later: 0, base: 'USD', daily: -9, daily_usd: -9, closed_usd: -8, rest_usd: -1, value_usd: 9991 }
  const days = [day('2026-11-30', 5, { incomplete: true }), day('2026-12-06', 1.25), day('2026-12-21', 40.5), day('2026-12-22', -100.75, { account }), day('2026-12-23', 0)]
  await openDesk(page, { 'GET /health': health({ mode: 'live_trading' }), 'GET /backtests/calendar': ok({ days, holidays: ['2026-11-26', '2026-12-25'] }) })
  const calendar = card(page, 'Performance calendar')
  await expect(calendar).toContainText('December 2026')
  await expect(calendar).toContainText('Month−$59.00Days up / down2 / 1Best day+$40.50 (Dec 21)Worst day−$100.75 (Dec 22)Trades6')
  await expect(calendar).toContainText('SunMonTueWedThuFriWeek') // a Sunday traded, no Saturday did
  await expect(calendar.getByText('Closed', { exact: true })).toHaveCount(1)
  await expect(calendar.getByText('−$60', { exact: true })).toBeVisible() // the week, rounded; the day below it too
  await expect(calendar.getByRole('button', { name: /^December 22/ })).toContainText('−$101')
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(calendar.getByRole('button', { name: /^December 22/ })).toHaveText(/−101/, { useInnerText: true }) // no dollar sign on a phone
  const next = await calendar.getByRole('button', { name: 'Next month' }).boundingBox()
  expect(next.x + next.width).toBeLessThan(390) // the header fits
  await page.setViewportSize({ width: 1600, height: 1000 })
  const day22 = calendar.getByRole('button', { name: 'December 22: −$100.75, 2 trades' })
  await expect(calendar.getByRole('tooltip')).toHaveCount(0)
  await day22.hover() // its algos float over the calendar, without a click
  await expect(calendar.getByRole('tooltip')).toContainText('Top Trade Rate2')
  await expect(calendar.getByRole('tooltip')).toContainText('−$100.75')
  await calendar.getByRole('heading', { name: 'Performance calendar' }).hover()
  await expect(calendar.getByRole('tooltip')).toHaveCount(0)
  await day22.click()
  await expect(calendar).toContainText('Tuesday, December 22')
  await expect(calendar.getByRole('listitem')).toHaveText('Top Trade Rate2 trades −$100.75')
  await expect(calendar).toContainText('TWS showed −$9.00 for the day at 17:07')
  await calendar.getByRole('tab', { name: '%' }).click() // of what the account was worth before: saved on the 22nd, worked back before it
  await expect(calendar).toContainText('Best day+0.41% (Dec 21)Worst day−1.01% (Dec 22)')
  await expect(calendar).toContainText('Month−0.59%')
  await expect(calendar.getByRole('listitem')).toHaveText('Top Trade Rate2 trades −1.01%')
  await expect(calendar.getByText('−0.60%', { exact: true })).toBeVisible() // the week
  await calendar.getByRole('tab', { name: '$' }).click()
  await calendar.getByRole('button', { name: /^December 23/ }).click()
  await expect(calendar).toContainText('No trade was closed on this day.')
  await expect(calendar.getByRole('button', { name: 'Next month' })).toBeDisabled()
  await calendar.getByRole('button', { name: 'Previous month' }).click()
  await expect(calendar).toContainText('November 2026')
  await expect(calendar).toContainText('MonTueWedThuFriWeek')
  await expect(calendar).not.toContainText('Sun')
  await expect(calendar.getByRole('button', { name: 'Previous month' })).toBeDisabled()
  await calendar.getByRole('button', { name: /^November 30/ }).click()
  await expect(calendar).toContainText('its later fills are missing')
})

test('live percentages without a saved account value: from what it is worth now, a dash when that is unknown', async ({ page }) => {
  const day = (d, net) => ({ day: d, net, trades: 1, fees: 1, algos: [], account: null, incomplete: false })
  const b = await openDesk(page, { 'GET /health': health({ mode: 'live_trading' }), 'GET /account/profile': DOWN, 'GET /backtests/calendar': ok({ days: [day('2026-12-21', -1000), day('2026-12-22', 1000)], holidays: [] }) })
  const calendar = card(page, 'Performance calendar')
  await calendar.getByRole('tab', { name: '%' }).click()
  await expect(calendar.getByRole('button', { name: 'December 21: —, 1 trade' })).toBeVisible()
  b.on('GET /account/profile', ok([{ tag: 'NetLiquidation', value: 100000, currency: 'USD', account: 'DU0' }]))
  await expect(calendar.getByRole('button', { name: 'December 21: −1.00%, 1 trade' })).toBeVisible({ timeout: 20_000 }) // of 100,000
  await expect(calendar.getByRole('button', { name: 'December 22: +1.01%, 1 trade' })).toBeVisible() // of 99,000
})

test("a paper account's percentages are of 250,000 in its own currency, whatever it is worth", async ({ page }) => {
  const day = (d) => ({ day: d, net: -1000, trades: 1, fees: 1, algos: [], account: { at: `${d}T17:07:00-05:00`, later: 0, base: 'CAD', daily: -1250, daily_usd: -1000, closed_usd: -1000, rest_usd: 0, value_usd: 5000 }, incomplete: false })
  const profile = [{ tag: 'NetLiquidation', value: 9000, currency: 'CAD', account: 'DU0' }, { tag: 'ExchangeRate', value: 1.25, currency: 'USD', account: 'DU0' }]
  await openDesk(page, { 'GET /account/profile': ok(profile), 'GET /backtests/calendar': ok({ days: [day('2026-12-21'), day('2026-12-22')], holidays: [] }) })
  const calendar = card(page, 'Performance calendar')
  await calendar.getByRole('tab', { name: '%' }).click()
  for (const d of [21, 22]) await expect(calendar.getByRole('button', { name: `December ${d}: −0.50%, 1 trade` })).toBeVisible() // 1,000 of 200,000 USD
  await expect(calendar).toContainText('Month−1.00%')
  await expect(calendar).toContainText("Percent of 250,000 in the paper account's currency")
})

test('past the day loss limit the page says so, and what it means on paper and live', async ({ page }) => {
  const day_loss = { limit_pct: 1, daily: -400, limit: 1000, currency: 'CAD', hit_at: null, blocks: false }
  const b = await openDesk(page, { 'GET /health': health({ day_loss }) })
  await expect(page.getByTitle('Day loss limit −CA$1,000.00 (1% of the account)')).toBeVisible()
  await expect(page.getByText('day loss limit')).toHaveCount(0)
  const hit = { ...day_loss, daily: -1100, hit_at: '2026-12-28T11:02:00-05:00' }
  b.on('GET /health', health({ day_loss: hit }))
  await expect(page.getByRole('alert')).toHaveText(/passed its day loss limit \(1% of its value\) at 11:02 ET — on a paper account this is a warning only/, { timeout: 15_000 })
  b.on('GET /health', health({ mode: 'live_trading', day_loss: { ...hit, blocks: true } }))
  await expect(page.getByRole('alert')).toHaveText(/nothing new is opened until the next trading day\. Closes and stops work\./, { timeout: 15_000 })
})

test('the news card draws the first 20 stories and the rest when asked', async ({ page }) => {
  const story = (n, over) => ({ seq: n, symbol: 'KBH', source: 'DJ-N', title: `Story ${n}`, time: `2026-12-23T13:${String(n).padStart(2, '0')}:00-05:00`, same_as: null, kind: 'earnings', importance: 'high', tone: 0.5, ...over })
  const items = [...Array.from({ length: 24 }, (_, n) => story(n)), story(24, { source: 'SEC 8-K', title: 'A filing', tone: null })]
  await openDesk(page, { 'GET /news/feed': ok({ items, seq: 25, dropped: 0, sec: {} }) })
  const news = card(page, 'News')
  await expect(news.getByRole('listitem')).toHaveCount(20)
  await expect(news).toContainText('filing: not scored')
  await news.getByRole('button', { name: 'Show all 25' }).click()
  await expect(news.getByRole('listitem')).toHaveCount(25)
  await news.getByRole('button', { name: 'Show fewer' }).click()
  await expect(news.getByRole('listitem')).toHaveCount(20)
})

test('on a phone every chart button is on the screen, a position selected', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await openDesk(page)
  const chart = page.locator('section').filter({ has: page.getByRole('group', { name: 'Interval' }) })
  await expect(chart).toContainText('LONG 250')
  for (const name of ['1m', '1D', 'TradingView']) {
    const box = await chart.getByRole('button', { name, exact: true }).boundingBox()
    expect(box.x).toBeGreaterThanOrEqual(0)
    expect(box.x + box.width).toBeLessThanOrEqual(374) // the card's right edge
  }
})
