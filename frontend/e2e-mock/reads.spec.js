// A read that fails must never look like an empty answer: "no positions" says the account is flat, and
// "no stop" invites a second one.
import { expect, test } from '@playwright/test'
import { AAPL, ALGOS, GME, card, checkDesk, fail, ok, openDesk } from './backend.js'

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
