// What a choice on the page changes in the request that follows it: the time in force, the sessions, the size,
// the price, the legs. And the positions the other tests don't hold: a short one, one already half protected.
import { expect, test } from '@playwright/test'
import { AAPL, ALGOS, ALLOCATOR, CREDIT, DEBIT, GME, PUT, RUNS, SPY_CALL, card, checkDesk, expectSent, health, ok, openDesk, quote, runList, toast } from './backend.js'

const dialog = (page) => page.getByRole('dialog')
const confirm = (page, name) => dialog(page).getByRole('button', { name, exact: true }).click()
const PLACED = { orderId: 900, status: 'Submitted' }
const TSLA_SHORT = { symbol: 'TSLA', secType: 'STK', conId: 3, position: -150, avgCost: 210, marketPrice: 200, marketValue: -30000, unrealizedPNL: 1500, realizedPNL: 0 }
const only = (row) => ({ 'GET /positions/': ok([row]), 'GET /orders/open': ok([]), 'GET /algos/': ok([]) })

test.afterEach(checkDesk)

// ---- order ticket

test('a limit order takes the price clicked, the time in force and the hours chosen', async ({ page }) => {
  const b = await openDesk(page, { 'POST /orders/limit': ok(PLACED) })
  const t = card(page, 'Order ticket')
  await t.getByRole('tab', { name: 'Market', exact: true }).click()
  await t.getByTitle('Use ask as price').click() // a price makes it a limit order
  await expect(t.getByRole('spinbutton', { name: 'Limit' })).toHaveValue('200.02')
  await t.getByRole('spinbutton', { name: 'Quantity' }).fill('5')
  await t.getByRole('combobox', { name: 'Time in force' }).selectOption('GTC')
  await t.getByRole('checkbox', { name: 'Allow outside regular hours' }).check()
  await t.locator('button[type=submit]').click()
  await expectSent(b, 'limit good till cancelled at any hour')
})

test('in extended hours an order can be kept to regular hours', async ({ page }) => {
  const b = await openDesk(page, { 'GET /health': health({ session: 'EXT' }), 'POST /orders/limit': ok(PLACED) })
  const t = card(page, 'Order ticket')
  await expect(t.getByRole('checkbox', { name: 'Allow outside regular hours' })).toBeChecked()
  await t.getByRole('checkbox', { name: 'Allow outside regular hours' }).uncheck()
  await t.getByRole('tab', { name: 'Sell', exact: true }).click()
  await t.getByRole('spinbutton', { name: 'Quantity' }).fill('5')
  await t.getByRole('spinbutton', { name: 'Limit' }).fill('201.25')
  await t.locator('button[type=submit]').click()
  await expectSent(b, 'limit kept to regular hours')
})

test('what was typed for one stock never reaches another', async ({ page }) => {
  const b = await openDesk(page)
  const t = card(page, 'Order ticket')
  await t.getByRole('spinbutton', { name: 'Quantity' }).fill('500')
  await t.getByRole('spinbutton', { name: 'Limit' }).fill('199')
  const lookup = card(page, 'Watchlist').getByRole('textbox', { name: 'Look up symbol' })
  await lookup.fill(' ko ')
  await lookup.press('Enter')
  await expect(t.locator('button[type=submit]')).toHaveText(/^Buy\s+KO limit$/)
  await expect(t.getByRole('spinbutton', { name: 'Quantity' })).toHaveValue('')
  await expect(t.getByRole('spinbutton', { name: 'Limit' })).toHaveValue('')
  await expect(lookup).toHaveValue('')
  await lookup.press('Enter') // nothing typed: nothing changes
  await expect(card(page, 'Options · KO')).toBeVisible()
  expect(b.sent).toEqual([])
})

test('Protect on a short position buys above the market', async ({ page }) => {
  const b = await openDesk(page, { ...only(TSLA_SHORT), 'POST /orders/stop': ok(PLACED) })
  const t = card(page, 'Order ticket')
  await t.getByRole('button', { name: 'Protect' }).click()
  await t.locator('button[type=submit]').click()
  await expectSent(b, 'stop for a short from the ticket')
})

test('a bracket sized for another risk, with the numbers it shows', async ({ page }) => {
  await openDesk(page)
  const t = card(page, 'Order ticket')
  await t.getByRole('tab', { name: 'Bracket', exact: true }).click()
  await t.getByRole('spinbutton', { name: 'Entry limit' }).fill('200')
  await t.getByRole('spinbutton', { name: 'Stop' }).fill('195')
  await t.getByRole('spinbutton', { name: 'Target' }).fill('203')
  await t.getByRole('spinbutton', { name: 'Size by risk $' }).fill('60')
  await t.getByRole('button', { name: 'Size', exact: true }).click()
  await expect(t.getByRole('spinbutton', { name: 'Quantity' })).toHaveValue('12') // $60 at $5 a share
  await expect(t).toContainText(/Risk\$60\.00/)
  await expect(t).toContainText('0.60R') // $3 to gain for $5 at risk
  await t.getByRole('spinbutton', { name: 'Size by risk $' }).fill('1')
  await t.getByRole('button', { name: 'Size', exact: true }).click()
  await expect(t.getByRole('spinbutton', { name: 'Quantity' })).toHaveValue('1') // never none
})

// ---- Protect card

const shortHedge = ok({
  symbol: 'TSLA', quantity: -150, price: 200, value: -30000, days: 251, vol: 0.5, var95: 1500,
  stop: { method: '2 x ATR(14)', multiple: 2, atr: 5, price: 210, distance_pct: 0.05, max_loss: 1500, action: 'BUY', quantity: 150 },
  hedges: [{ etf: 'IYW', beta: 1, corr: 0.5, etf_price: 200, shares: 150, action: 'BUY', notional: 30000, variance_cut: 0.25, observations: 250 }],
})
const CALL = { ...PUT, symbol: 'TSLA', title: 'Protective call', strategy: 'protective_call', quantity: 1, legs: [{ ...PUT.legs[0], strike: 220, right: 'C' }], net_mid: 6, risk: { ...PUT.risk, max_loss_total: 2600 } }

test('protect a short: a stop above it, a call for each 100 shares, or the index bought', async ({ page }) => {
  const b = await openDesk(page, {
    ...only(TSLA_SHORT), 'GET /positions/hedge/*': shortHedge, 'POST /options/strategy/preview': ok(CALL),
    'POST /orders/stop': ok(PLACED), 'POST /orders/market': ok(PLACED), 'POST /options/order': ok(PLACED),
  })
  const protect = card(page, 'Protect')
  await protect.getByRole('button', { name: 'Place stop' }).click()
  await expect(dialog(page)).toContainText('BUY stop 150 TSLA @ 210.00')
  await confirm(page, 'Place order')
  await expect(dialog(page)).toHaveCount(0)
  await expect(protect).toContainText('Weak') // the index explains a quarter of its moves
  await protect.getByRole('button', { name: 'Place hedge' }).click()
  await confirm(page, 'Place order')
  await expect(dialog(page)).toHaveCount(0)
  await protect.getByRole('button', { name: 'Price call' }).click()
  await expect(protect).toContainText('Covers 100 of the 150 shares; the other 50 stay exposed')
  await protect.getByRole('button', { name: 'Buy call' }).click()
  await confirm(page, 'Place order')
  await expectSent(b, 'protect a short with a stop', 'protect a short with the index', 'price a call for a short', 'protect a short with a call')
})

test('protect only what no stop covers yet, and a collar that pays', async ({ page }) => {
  const half = { orderId: 44, symbol: 'AAPL', secType: 'STK', action: 'SELL', orderType: 'STP', quantity: 100, filled: 0, remaining: 100, auxPrice: 180, tif: 'GTC', status: 'PreSubmitted' }
  const collar = { ...PUT, title: 'Collar', strategy: 'collar', quantity: 1, legs: [PUT.legs[0], { ...PUT.legs[0], action: 'SELL', strike: 210, right: 'C' }], net_mid: -0.45, warnings: ['Pricing assumes the shares are held', 'The market is wide'] }
  const b = await openDesk(page, { ...only(AAPL), 'GET /orders/open': ok([half]), 'POST /options/strategy/preview': ok(collar), 'POST /orders/stop': ok(PLACED), 'POST /options/order': ok(PLACED) })
  const protect = card(page, 'Protect')
  await expect(protect).toContainText('100 already covered: protecting the other 150')
  await protect.getByRole('button', { name: 'Place stop' }).click()
  await confirm(page, 'Place order')
  await expect(dialog(page)).toHaveCount(0)
  await protect.getByRole('button', { name: 'Price collar' }).click()
  await expect(protect).toContainText('Pays $45.00')
  await expect(protect).toContainText('The market is wide')
  await expect(protect).not.toContainText('Pricing assumes')
  await protect.getByRole('button', { name: 'Buy collar' }).click()
  await expect(dialog(page)).toContainText('a credit of 0.4500 a share ($45.00)')
  await confirm(page, 'Place order')
  await expectSent(b, 'protect the rest with a stop', 'price a collar', 'protect with a collar')
})

test('no market hedge that would undo another one: IB nets the shares', async ({ page }) => {
  const voo = { ...GME, symbol: 'VOO', conId: 9, position: 30, marketPrice: 500, marketValue: 15000 }
  await openDesk(page, { 'GET /positions/': ok([AAPL, voo]), 'GET /orders/open': ok([]), 'GET /algos/': ok([]) })
  const protect = card(page, 'Protect')
  await expect(protect).toContainText('Would offset the 30 VOO you hold as another hedge (IB nets shares). Use a stop.')
  await expect(protect.getByRole('button', { name: 'Place hedge' })).toHaveCount(0)
})

test('an index position of the right size is the hedge: nothing left to protect', async ({ page }) => {
  const voo = { ...GME, symbol: 'VOO', conId: 9, position: -55, marketPrice: 500, marketValue: -27500 } // 60 suggested, 80% is enough
  await openDesk(page, { 'GET /positions/': ok([AAPL, voo]), 'GET /orders/open': ok([]), 'GET /algos/': ok([]) })
  const row = (symbol) => card(page, 'Positions').getByRole('row', { name: new RegExp(`^${symbol}`) })
  await expect(row('AAPL')).toContainText('β-hedged')
  await expect(row('VOO')).toContainText('Hedge leg')
  await expect(page.getByRole('heading', { name: 'Protect' })).toHaveCount(0)
})

test('a long put covers its 100 shares each', async ({ page }) => {
  const put = { ...SPY_CALL, symbol: 'AAPL', conId: 7002, position: 3, right: 'P', strike: 190 }
  await openDesk(page, { 'GET /positions/': ok([AAPL, put]), 'GET /orders/open': ok([]), 'GET /algos/': ok([]) })
  await expect(card(page, 'Positions').getByRole('row', { name: /^AAPL/ })).toContainText(/Put|Option/i)
  await expect(page.getByRole('heading', { name: 'Protect' })).toHaveCount(0)
})

// ---- options

// Until 2026-12-24 a click on the word "Contracts" switched to sizing by risk, and one on "Price at" took a
// typed limit price away: each label belonged to the first button inside it.
test('a click on a label changes nothing', async ({ page }) => {
  await openDesk(page)
  const panel = card(page, 'Options · AAPL')
  const word = (text) => panel.getByText(text, { exact: true }).click()
  await word('Contracts')
  await expect(panel.getByRole('spinbutton', { name: 'Contracts' })).toBeFocused() // as a label should
  await panel.getByRole('button', { name: 'Build & price' }).click()
  const limit = panel.getByRole('spinbutton', { name: /^Limit, net debit/ })
  await limit.fill('3.05')
  await word('Price at')
  await expect(limit).toHaveValue('3.05')
  await panel.getByRole('tab', { name: 'Mid' }).click() // the button itself still does
  await expect(limit).toHaveValue('')
})

test('an option order at the natural price, then at a price typed in', async ({ page }) => {
  const b = await openDesk(page, { 'POST /options/order': ok(PLACED) })
  const panel = card(page, 'Options · AAPL')
  await panel.getByRole('spinbutton', { name: 'Contracts' }).fill('3')
  await panel.getByRole('button', { name: 'Build & price' }).click()
  await panel.getByRole('tab', { name: 'Natural' }).click()
  await panel.getByRole('button', { name: 'Place order' }).click()
  await confirm(page, 'Send order')
  await expect(dialog(page)).toHaveCount(0)
  await panel.getByRole('spinbutton', { name: /^Limit, net debit/ }).fill('3.05')
  await panel.getByRole('button', { name: 'Place order' }).click()
  await confirm(page, 'Send order')
  await expect(dialog(page)).toHaveCount(0)
  await panel.getByRole('button', { name: 'Refresh prices' }).click()
  await expect(panel.getByRole('spinbutton', { name: /^Limit, net debit/ })).toHaveValue('') // no old price kept
  await expectSent(b, 'preview three contracts', 'place at the natural price', 'place at a typed price', 'preview three contracts')
})

test('a credit typed as a positive number is sent as one, and without quotes a price is needed', async ({ page }) => {
  const blind = { ...CREDIT, net_mid: null, net_natural: null, risk: null, legs: CREDIT.legs.map((l) => ({ ...l, action: 'SELL', bid: null, ask: null, mid: null })) }
  const b = await openDesk(page, { 'POST /options/strategy/preview': ok(blind), 'POST /options/order': ok(PLACED) })
  const panel = card(page, 'Options · AAPL')
  await panel.getByRole('button', { name: 'Build & price' }).click()
  await expect(panel).toContainText('No two-sided quote: enter a limit price')
  await expect(panel.getByRole('button', { name: 'Place order' })).toBeDisabled()
  await panel.getByRole('spinbutton', { name: /^Limit, net credit/ }).fill('1.7')
  await panel.getByRole('button', { name: 'Place order' }).click()
  await confirm(page, 'Send order')
  await expect.poll(() => b.actions.length).toBe(1)
  expect(b.actions[0].body.limit_price).toBe(-1.7)
})

test('the strategies the trend suggests, and a risk budget of its own', async ({ page }) => {
  const recommendation = { strategy: 'bull_call_spread', alternatives: ['bull_put_spread'], with_shares: 'covered_call', rationale: 'Because' }
  const regime = { symbol: 'AAPL', trend: 'uptrend', direction_score: 3, volatility: 'high', vol_rank_source: 'hv', squeeze: true, close: 200, indicators: { iv_rank: 71.6 }, recommendation }
  const strategies = [CREDIT, DEBIT, { strategy: 'covered_call', title: 'Covered call', with_shares: true }].map((s) => ({ name: s.strategy, title: s.title, bias: 'bullish', target_dte: 30, notes: `About ${s.title}`, with_shares: !!s.with_shares, shares_side: 1, legs: [] }))
  const b = await openDesk(page, { 'GET /options/regime/*': ok(regime), 'GET /options/strategies': ok({ strategies }) })
  const panel = card(page, 'Options · AAPL')
  await expect(panel).toContainText('Premium rich · rank 72')
  await expect(panel).toContainText('Squeeze')
  const chosen = panel.getByRole('combobox', { name: 'Strategy' })
  for (const [button, name] of [['Bull call spread', 'bull_call_spread'], ['Covered call', 'covered_call'], ['Bull put spread', 'bull_put_spread']]) {
    await panel.getByRole('button', { name: button, exact: true }).click()
    await expect(chosen).toHaveValue(name)
  }
  await expect(panel).toContainText('About Bull put spread')
  await panel.getByText('size by risk').click()
  await panel.getByRole('spinbutton', { name: 'Max loss $' }).fill('750')
  await panel.getByRole('spinbutton', { name: 'Days to expiry' }).fill('0')
  await expect(panel.getByRole('button', { name: 'Build & price' })).toBeDisabled()
  await panel.getByRole('spinbutton', { name: 'Days to expiry' }).fill('')
  await panel.getByRole('button', { name: 'Build & price' }).click()
  await expectSent(b, 'preview for another risk budget')
})

test('legs from the chain: another expiration, a leg turned round, removed, and four at most', async ({ page }) => {
  const [near, far] = ['20300118', '20300215']
  const row = (expiry) => (strike, right, mid) => ({ strike, right, expiry, bid: mid - 0.05, ask: mid + 0.05, mid, delta: 0.4 })
  const rows = (expiry) => [[190, 'C', 12], [200, 'C', 5.2], [210, 'C', 2], [190, 'P', 1.5], [200, 'P', 4.8]].map(([k, r, mid]) => row(expiry)(k, r, mid + (expiry === far ? 1 : 0)))
  const b = await openDesk(page, {
    'GET /options/chain/*': ok({ symbol: 'AAPL', multiplier: '100', expirations: [near, far], strikes: [190, 200, 210] }),
    'GET /options/quotes/*': (r) => ok({ symbol: r.last, underlying_price: 201, options: rows(new URLSearchParams(r.path.split('?')[1]).get('expiry')) }),
  })
  const panel = card(page, 'Options · AAPL')
  await panel.getByRole('tab', { name: 'Chain' }).click()
  const legs = panel.getByRole('listitem')
  const click = (price) => panel.getByRole('button', { name: price, exact: true }).click()
  await click('5.25')
  await click('5.15') // the same call the other way round
  await expect(legs).toHaveCount(1)
  await expect(legs).toContainText('SELL')
  await click('5.15') // and again: gone
  await expect(legs).toHaveCount(0)
  await panel.getByRole('combobox', { name: 'Expiration' }).selectOption(far)
  for (const price of ['13.05', '6.25', '2.95', '2.55']) await click(price)
  await expect(legs).toHaveCount(4)
  await click('5.85') // a fifth isn't taken
  await expect(legs).toHaveCount(4)
  await legs.first().getByRole('button', { name: /^Remove/ }).click()
  await legs.first().getByRole('button', { name: /^Remove/ }).click()
  await panel.getByRole('button', { name: 'Price legs' }).click()
  await expectSent(b, 'preview two legs of a later month')
})

// ---- algos

test('a card says when stops cover more or less than is held, and what needs a restart', async ({ page }) => {
  const stop = (id) => ({ orderId: id, orderType: 'STP' })
  const protection = {
    GME: { status: 'over', shares: 40, covered: 80, expected: true, orders: [stop(1), stop(2)] },
    KO: { status: 'under', shares: 10, covered: 4, expected: true, orders: [stop(3)] },
    T: { status: 'none', shares: -7, covered: 0, expected: true, orders: [] },
    F: { status: 'pending', shares: 5, covered: 0, expected: true, orders: [] },
    SOXS: { status: 'none', shares: 5, covered: 0, expected: false, orders: [] },
    SPY: { status: 'over', shares: 3, covered: 6, expected: false, orders: [stop(4), stop(5)] },
  }
  const algo = { ...ALGOS[1], protection, symbols: ['KO', 'PEP'], run_env: { ORB_SYMBOLS: 'A,B,C,D', X: '1' }, run_env_stale: { X: { running: null, current: '1' } }, code_stale: ['backend/algo/a.py'] }
  await openDesk(page, { 'GET /algos/': ok([algo]) })
  const box = card(page, 'Algos')
  await expect(box).toContainText('GME 40 sh: stops cover more than held (80 in 2 orders)')
  await expect(box).toContainText('KO 10 sh: stops cover part (4 in 1 order)')
  await expect(box).toContainText('T 7 sh: no stop (0 in 0 orders)')
  await expect(box).not.toContainText('SOXS') // none by design
  await expect(box).toContainText('SPY 3 sh: stops cover more than held') // two are one too many, whatever the design
  await expect(box).not.toContainText('F 5 sh') // just filled
  await expect(box).toContainText('ORB_SYMBOLS: 4 symbols')
  await expect(box).toContainText('Symbols: KO, PEP')
  await expect(box.getByText('restart to apply')).toHaveAttribute('title', /X: running \(unset\) → 1[\s\S]*backend\/algo\/a\.py/)
})

test('a recorder stops, and its log opens', async ({ page }) => {
  const recorder = { ...ALGOS[3], running: true, pid: 9, recording: { last_write: '2026-12-21T15:00:00+00:00', age_s: 1, expected: true, stale: false }, last_run: { file: 'b.log', counts: {}, last_line: { text: 'SPY 100 books' } } }
  const b = await openDesk(page, {
    'GET /algos/': ok([recorder]), 'POST /algos/book_recorder/stop': ok({ status: 'stopping', pid: 9 }),
    'GET /algos/book_recorder/log': ok({ key: 'book_recorder', file: 'b.log', lines: [] }),
  })
  const row = page.getByRole('region', { name: 'Data recorders' })
  await expect(row).toContainText('SPY 100 books')
  await row.getByRole('button', { name: 'Stop' }).click()
  await expect(dialog(page)).toContainText('What it saved so far is kept.')
  await confirm(page, 'Stop')
  await expectSent(b, 'stop a recorder')
  await expect(row).toContainText('Stopping…')
  await row.getByRole('button', { name: 'Book Recorder log' }).click()
  await expect(page.getByRole('complementary')).toContainText('Nothing to show for this filter')
  await page.keyboard.press('Escape')
  await expect(page.getByRole('complementary')).toHaveCount(0)
})

// ---- backtests

const summary = (net, over = {}) => ({ net_pnl: net, trades: 10, win_rate: 0.5, avg_trade: net / 10, profit_factor: 1, max_drawdown: -5, sharpe: 0.1, ...over })
const SWEEP = {
  ...RUNS.bt_empty, id: 'bt_sweep', kind: 'sweep', combos: 3, params: ['STOP_VOL_MULT', 'TTR_FLIP_EXIT'], set: ['TTR_RANK=1'], grid: ['STOP_VOL_MULT=1.0,1.5,2.0'],
  rows: [[1, 12, true], [2, -30, false], [1.5, 40, null]].map(([mult, net, flip]) => ({ params: { STOP_VOL_MULT: mult, TTR_FLIP_EXIT: flip }, summary: summary(net), errors: net < 0 ? 2 : 0 })),
}

test('a sweep: ranked by result, sorted by any column, and run again with its settings', async ({ page }) => {
  const b = await openDesk(page, { 'GET /backtests/': runList([SWEEP]), 'GET /backtests/bt_sweep': ok(SWEEP), 'POST /backtests/run': ok({ id: 'bt_sweep' }) })
  const panel = card(page, 'Backtests')
  await expect(panel).toContainText('3 combinations, 2 profitable')
  const first = () => panel.getByRole('row').nth(1)
  await expect(first()).toContainText(/1\.5None.*40\.00/)
  await expect(panel.getByRole('row').nth(3)).toContainText('2 err')
  await panel.getByRole('button', { name: 'STOP_VOL_MULT' }).click()
  await expect(first()).toContainText(/2False/)
  await panel.getByRole('button', { name: /^STOP_VOL_MULT/ }).click() // the other way
  await expect(first()).toContainText(/1True/)
  await panel.getByRole('button', { name: 'Tweak & rerun' }).click()
  await expect(dialog(page).getByLabel('Overrides')).toHaveValue('TTR_RANK=1')
  await expect(dialog(page).getByLabel('Grid')).toHaveValue('STOP_VOL_MULT=1.0,1.5,2.0')
  await expect(dialog(page).getByLabel('From')).toHaveValue('2026-12-01')
  await confirm(page, 'Run sweep')
  await expectSent(b, 'run a sweep again')
})

const trade = (symbol, day, pnl, over = {}) => ({ symbol, side: 'long', shares: 5, entry_time: `2026-12-0${day}T10:00:00-05:00`, exit_time: `2026-12-0${day}T10:30:00-05:00`, entry_price: 200, exit_price: 200 + pnl / 5, pnl, fees: 2, minutes: 30, exit_type: 'TARGET', ...over })
const TRADED = {
  ...RUNS.bt_trade, id: 'bt_trades', overrides: { TTR_RANK: false }, set: [],
  trades: [trade('AAPL', 1, 10), trade('KO', 1, -4, { side: 'short' }), trade('T', 2, 6), trade('F', 2, 0, { exit_time: null, exit_type: 'OPEN' })],
  summary: { ...RUNS.bt_trade.summary, net_pnl: 12, trades: 3, daily_pnl: { '2026-12-01': 6, '2026-12-02': 6 }, open_positions: 1, open_pnl: 3 },
}

test("a backtest's trades: sorted, one picked, and read off the charts with the keyboard and the pointer", async ({ page }) => {
  const bars = Array.from({ length: 91 }, (_, i) => [Date.parse('2026-12-01T14:30:00Z') / 1000 + 60 * i, 200, 201.5, 199.5, 200 + i / 90, 1000 + i])
  const b = await openDesk(page, {
    'GET /backtests/': runList([TRADED]), 'GET /backtests/bt_trades': ok(TRADED), 'GET /backtests/bars/*': (r) => ok({ symbol: r.last, minutes: 1, bars }),
  })
  const panel = card(page, 'Backtests')
  await expect(panel).toContainText('1 position still open at the end (+$3.00 unrealized), not counted above.')
  const trades = panel.getByRole('table')
  await expect(trades.getByRole('row').nth(1)).toContainText('AAPL')
  await trades.getByRole('button', { name: 'Net P&L' }).click()
  await trades.getByRole('button', { name: /^Net P&L/ }).click() // the worst first
  await expect(trades.getByRole('row').nth(1)).toContainText('KO')
  await trades.getByRole('row', { name: /^KO/ }).click()
  await expect(panel.getByRole('img', { name: /^KO price around the short trade/ })).toBeVisible()
  expect(b.reads).toContain('/backtests/bars/KO?start=2026-12-01T14:30:00.000Z&end=2026-12-01T16:00:00.000Z')

  const equity = panel.getByRole('img', { name: /^Cumulative net profit/ })
  await equity.focus()
  await page.keyboard.press('ArrowLeft') // from the last trade to the one before
  await expect(equity).toHaveAccessibleName(/After trade 2: \+\$6\.00/)
  await page.keyboard.press('ArrowRight')
  await expect(equity).toHaveAccessibleName(/After trade 3: \+\$12\.00/)
  await page.keyboard.press('Enter') // picks it
  await expect(panel.getByRole('img', { name: /^T price around the long trade/ })).toBeVisible()
  const days = panel.getByRole('img', { name: /^Net profit and loss per day over 2 days/ })
  await days.focus()
  await page.keyboard.press('ArrowLeft')
  await expect(days).toHaveAccessibleName(/Dec 1: \+\$6\.00/)
  await expect(days).toContainText('2 trades')
  const chart = panel.getByRole('img', { name: /^T price/ })
  await chart.hover({ position: { x: 60, y: 100 } }) // its first bars
  await expect(chart).toContainText('High201.50')
  await page.mouse.move(0, 0)
  await expect(chart).not.toContainText('High201.50')
  await equity.hover({ position: { x: 60, y: 100 } })
  await expect(equity).toContainText('#1 AAPL long')
})

test('a run from the command line is repeated with its settings written out', async ({ page }) => {
  await openDesk(page, { 'GET /backtests/': runList([TRADED]), 'GET /backtests/bt_trades': ok({ ...TRADED, source: 'cli' }), 'GET /backtests/bars/*': ok({ symbol: 'AAPL', minutes: 1, bars: [] }) })
  await card(page, 'Backtests').getByRole('button', { name: 'Tweak & rerun' }).click()
  await expect(dialog(page).getByLabel('Overrides')).toHaveValue('TTR_RANK=False')
  await expect(dialog(page).getByLabel('From')).toHaveValue('') // its days came from its own data folder
})

// ---- what the pointer reads, and the symbol a click selects

test('the payoff of an option order at a price', async ({ page }) => {
  await openDesk(page)
  const panel = card(page, 'Options · AAPL')
  await panel.getByRole('button', { name: 'Build & price' }).click()
  const payoff = panel.getByRole('img', { name: /^Profit and loss at expiry/ })
  await payoff.focus()
  await page.keyboard.press('ArrowRight') // from today's price to the next point of the curve
  await expect(payoff).toHaveAccessibleName(/At 203\.20: /)
  await page.keyboard.press('ArrowRight')
  await expect(payoff).toHaveAccessibleName(/At 210\.00: \+\$680\.00/)
  await payoff.hover({ position: { x: 60, y: 100 } })
  await expect(payoff).toHaveAccessibleName(/At 180\.00: .\$320\.00/)
})

test('the exposure of a position under the pointer', async ({ page }) => {
  await openDesk(page, { 'GET /positions/': ok([AAPL, TSLA_SHORT]) })
  const exposure = card(page, 'Exposure')
  await exposure.getByRole('listitem', { name: /^TSLA short/ }).hover()
  await expect(exposure).toContainText('Weight30.0%') // $30,000 of $100,000
  await expect(exposure).toContainText('Unrealized+$1,500.00')
  await page.mouse.move(0, 0)
  await expect(exposure).not.toContainText('Weight')
})

test('a book, an option position and a decision select their symbol', async ({ page }) => {
  const books = ['TSLA', 'NVDA'].map((symbol) => ({ symbol, age_s: 5, smart_depth: true, readers: { 'algo:top_trade_rate': 4.2, untagged: 0.1 } }))
  const decision = { id: '1', time: '2026-12-23T13:17:32-05:00', kind: 'news', symbol: 'KBH', title: 'KB HOME', said: 'passed', reason: 'Orders fell.', direction: 'down', chance: 0.6, days: 3, refused: [], result: null, ended: null, first_look: null, cost_usd: 0.01 }
  await openDesk(page, {
    'GET /market/depth/active': ok(books),
    'GET /agents/decisions': ok({ day: '2026-12-23', days: ['2026-12-23'], rows: [decision], looked_at: 1, tradable: 1, cost_usd: 0.01 }),
  })
  const t = card(page, 'Order ticket')
  const selected = (symbol) => expect(t.locator('button[type=submit]')).toContainText(symbol)
  const book = card(page, 'Order book')
  await book.getByRole('button', { name: 'NVDA' }).first().click()
  await selected('NVDA')
  await expect(book).toContainText('SMART depth')
  await expect(book).toContainText('untagged client')
  await card(page, 'Agent decisions').getByRole('button', { name: 'KBH' }).click()
  await selected('KBH')
  const options = card(page, 'Options · KBH')
  await options.getByRole('tab', { name: /^Positions/ }).click()
  await options.getByRole('row', { name: /^SPY/ }).click()
  await selected('SPY')
})

test('a message can be put away', async ({ page }) => {
  await openDesk(page, { 'POST /orders/quick': ok({ status: 'sent' }) })
  await card(page, 'Order ticket').getByRole('button', { name: 'Buy', exact: true }).click()
  await toast(page, 'Quick BUY AAPL: sent')
  await page.getByRole('button', { name: 'Dismiss' }).click()
  await expect(page.locator('[aria-live="polite"]')).toBeEmpty()
})

test('the request light turns amber with its reasons', async ({ page }) => {
  const runtime = { since: '2026-12-21T14:00:00+00:00', requests: { answered: 100, timed_out: 2, refused: 1, failed: 0, waiting: 0 }, throttling: true, streams: {}, errors: { 162: 3 }, warnings: { 2104: 1 } }
  await openDesk(page, { 'GET /health': health({ ib_runtime: runtime }), 'GET /market/quote/*': (r) => quote(r.last) })
  const light = page.getByRole('banner').getByTitle(/2 timed out/)
  await expect(light).toBeVisible()
  for (const text of [/throttling now/, /1 refused/, /errors 162×3/, /warnings 2104×1/]) await expect(light).toHaveAttribute('title', text)
})

// ---- allocator

test('the allocator shows each size with its parts and saves every setting', async ({ page }) => {
  const b = await openDesk(page, { 'POST /allocator/settings': ok(ALLOCATOR) })
  const a = card(page, 'Allocator')
  await expect(a).toContainText('Market calm')
  await expect(a).toContainText('Settings last changed 2026-12-20 18:05 ET by manual:dashboard.')
  await expect(a.getByRole('row', { name: /^RSI/ })).toContainText('1.00×0.50×1.20×23/1260.60×')
  await expect(a.getByRole('row', { name: /^Opening Range/ })).toContainText('1.00×tested: no better than chance0.80×23/1260.80×')
  for (const name of ["Size by the market's state", 'Size by risk']) await expect(a.getByRole('switch', { name })).not.toBeChecked() // off until somebody wants it
  await expect(a.getByRole('button', { name: 'Save' })).toBeDisabled()
  await a.getByRole('switch', { name: 'Size by risk' }).check()
  await a.getByRole('button', { name: 'Undo' }).click()
  await expect(a.getByRole('switch', { name: 'Size by risk' })).not.toBeChecked()
  await a.getByRole('switch', { name: 'Size by risk' }).check()
  await a.getByRole('switch', { name: "Size by the market's state" }).check()
  await a.getByRole('checkbox', { name: 'RSI(2) Pullback: by risk' }).uncheck()
  await a.getByRole('checkbox', { name: "Opening Range Breakout: by the market's state" }).check() // the owner decides otherwise
  await a.getByRole('spinbutton', { name: 'When calm' }).fill('0.4')
  await a.getByRole('spinbutton', { name: 'Never above' }).fill('1.25')
  await a.getByRole('spinbutton', { name: 'Opening Range Breakout: largest size' }).fill('1.2')
  await a.getByRole('button', { name: 'Save' }).click()
  await expectSent(b, 'allocator settings')
  await toast(page, 'Allocator settings saved')
})

test('on a live account the allocator asks before it changes a size', async ({ page }) => {
  const b = await openDesk(page, { 'GET /health': health({ mode: 'live_trading' }), 'POST /allocator/settings': ok(ALLOCATOR) })
  const a = card(page, 'Allocator')
  await a.getByRole('switch', { name: 'Size by risk' }).check()
  await a.getByRole('button', { name: 'Save' }).click()
  await expect(dialog(page)).toContainText('real money')
  expect(b.sent).toEqual([])
  await confirm(page, 'Save')
  await toast(page, 'Allocator settings saved')
  expect(b.sent).toHaveLength(1)
})
