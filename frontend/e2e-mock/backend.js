// A simulated backend, answered in the browser (page.route): the shapes are the real API's, cut to what
// the dashboard reads. A call no test planned for is a failure, so a new request can't go unnoticed.
import { readFileSync } from 'node:fs'
import { expect, test } from '@playwright/test'

/** What each action must send. backend/tests/test_dashboard_requests.py checks every one of these
 * against the real routes and their request models, so the two sides can't drift apart. */
export const REQUESTS = JSON.parse(readFileSync(new URL('./requests.json', import.meta.url), 'utf8'))

const EXPIRY = '20300118'
export const ok = (data) => ({ status: 200, body: { success: true, data } })
export const fail = (status, detail) => ({ status, body: { success: false, detail } })
/** The connection drops: no answer at all. */
export const OFFLINE = { offline: true }

export const health = (over = {}) => ({
  status: 200,
  body: {
    status: 'healthy', ib_connected: true, ib_server_connected: true, mode: 'paper_trading', session: 'RTH',
    market_data: { live: true, competing_since: null, blocked: [] }, connect_error: null, ib_runtime: null,
    portfolio: { synced: true, missing: [], missing_s: 0 },
    ...over,
  },
})
export const quote = (symbol, over = {}) =>
  ok({ symbol, bid: 199.98, ask: 200.02, last: 200, spread_pct: 0.0002, data_type: 'live', live: true, ...over })

export const AAPL = { symbol: 'AAPL', secType: 'STK', conId: 1, position: 250, avgCost: 190, marketPrice: 200, marketValue: 50000, unrealizedPNL: 2500, realizedPNL: 0 }
export const GME = { symbol: 'GME', secType: 'STK', conId: 2, position: 40, avgCost: 25, marketPrice: 26, marketValue: 1040, unrealizedPNL: 40, realizedPNL: 0 }
export const SPY_CALL = { symbol: 'SPY', secType: 'OPT', conId: 7001, position: 1, avgCost: 500, marketPrice: 5.5, marketValue: 550, unrealizedPNL: 50, realizedPNL: 0, expiry: EXPIRY, strike: 700, right: 'C', multiplier: '100' }
export const ORDER = { orderId: 41, symbol: 'KO', secType: 'STK', action: 'BUY', orderType: 'LMT', quantity: 10, filled: 0, remaining: 10, limitPrice: 60, tif: 'DAY', status: 'Submitted', orderRef: 'manual:dashboard' }
const GME_STOP = { orderId: 42, symbol: 'GME', secType: 'STK', action: 'SELL', orderType: 'STP', quantity: 40, filled: 0, remaining: 40, auxPrice: 24, tif: 'GTC', status: 'PreSubmitted', orderRef: 'algo:gap_continuation' }

const algo = (key, title, over = {}) => ({
  key, title, script: `${key}_algo.py`, style: 'Style', horizon: 'Intraday', summary: 'Summary', stage: 'paper', verdict: 'Verdict',
  sessions: ['RTH'], active_sessions: null, run_env: {}, running: false, pid: null, owned: {}, protection: {}, run_env_stale: {}, code_stale: [], last_run: null, ...over,
})
export const ALGOS = [
  algo('top_trade_rate', 'Top Trade Rate', { configurable_sessions: ['RTH', 'EXT', 'OVERNIGHT'] }),
  algo('gap_continuation', 'Gap Continuation', { running: true, pid: 77, owned: { GME: 40 } }),
  algo('old_idea', 'Old Idea', { stage: 'retired', verdict: 'No edge in any period', horizon: 'Multi-day', costs: 'up to $3 a day' }),
  algo('book_recorder', 'Book Recorder', { trades: false, recording: { last_write: null, age_s: null, expected: true, stale: true } }),
]

const leg = (action, strike, right, mid) => ({ action, ratio: 1, right, strike, expiry: EXPIRY, bid: mid - 0.05, ask: mid + 0.05, mid, iv: 0.3, delta: 0.4, greeks_source: 'ib', data_type: 'live' })
const priced = (title, strategy, legs, net, quantity = 1, over = {}) => ({
  symbol: 'AAPL', underlying_price: 200, quantity, multiplier: 100, legs, net_mid: net, net_natural: net > 0 ? net + 0.1 : net + 0.1, live: true, warnings: [], strategy, title,
  position_greeks: { delta: 20, gamma: 1, theta: -3, vega: 8 },
  risk: { max_profit: 680, max_loss: 320, breakevens: [203.2], pop: 0.45, curve: [[180, -320], [200, -320], [203.2, 0], [210, 680], [220, 680]] }, ...over,
})
const DEBIT_LEGS = [leg('BUY', 200, 'C', 5.2), leg('SELL', 210, 'C', 2.0)]
export const DEBIT = priced('Bull call spread', 'bull_call_spread', DEBIT_LEGS, 3.2)
export const CREDIT = priced('Bull put spread', 'bull_put_spread', [leg('SELL', 190, 'P', 4.1), leg('BUY', 180, 'P', 2.55)], -1.55)
export const PUT = priced('Protective put', 'protective_put', [leg('BUY', 190, 'P', 4.1)], 4.1, 2, { risk: { ...DEBIT.risk, max_loss_total: 2820 } })
export const LEGS = priced(undefined, undefined, DEBIT_LEGS, 3.2, 2)

const run = (id, status, over = {}) => ({
  id, kind: 'run', algo: 'top_trade_rate', status, started: '2026-12-01T19:45:33', source: 'dashboard', overrides: {}, set: [], grid: [], from: '2026-12-01', to: '2026-12-02',
  headline: null, combos: null, errors: [], console: ['line'], trades: [], ...over,
})
const TRADE = { symbol: 'AAPL', side: 'long', shares: 5, entry_time: '2026-12-01T10:00:00-05:00', exit_time: '2026-12-01T10:30:00-05:00', entry_price: 200, exit_price: 201, pnl: 3, fees: 2, minutes: 30, exit_type: 'TARGET' }
export const RUNS = {
  bt_empty: run('bt_empty', 'done'),
  bt_running: run('bt_running', 'running'),
  bt_trade: run('bt_trade', 'done', {
    trades: [TRADE], headline: { net_pnl: 3, trades: 1 },
    summary: { net_pnl: 3, fees: 2, trades: 1, win_rate: 1, days_traded: 1, daily_pnl: { '2026-12-01': 3 }, open_positions: 0, exits: { TARGET: { pnl: 3, trades: 1 } }, long: { pnl: 3, trades: 1 }, short: { pnl: 0, trades: 0 } },
  }),
}
export const runList = (runs) => ok({ runs, algos: [{ key: 'top_trade_rate', multi_day: false }], data: { symbols: ['AAPL'], first_day: '2026-11-24', last_day: '2026-12-21', extended_hours: true } })

const book = (symbol) => ({
  symbol, bids: [{ price: 199.98, size: 800, exchange: 'ARCA' }], asks: [{ price: 200.02, size: 300, exchange: 'NASDAQ' }],
  mid: 200, spread: 0.04, spread_pct: 0.0002, imbalance: 0.45, microprice: 200.009, age_s: 0.2,
})

function answers() {
  const bars = [0, 1, 2].map((i) => ({ date: `2026-12-21T09:3${i}:00-05:00`, open: 200, high: 201, low: 199, close: 200 + i / 10, volume: 1000 }))
  return {
    'GET /health': health(),
    'GET /account/profile': ok([{ tag: 'NetLiquidation', value: 100000, currency: 'USD', account: 'DU0' }]),
    'GET /account/pnl': ok([{ account: 'DU0', dailyPnL: 5, unrealizedPnL: 10, realizedPnL: 0 }]),
    'GET /positions/': ok([AAPL, GME, SPY_CALL]),
    'GET /orders/open': ok([ORDER, GME_STOP]),
    'GET /orders/executions': ok([{ execId: 'e1', time: '2026-12-21T15:00:00+00:00', symbol: 'KO', secType: 'STK', side: 'BOT', shares: 10, price: 60, orderId: 40, orderRef: 'manual:dashboard', commission: 1, realizedPNL: null }]),
    'GET /algos/': ok(ALGOS),
    'GET /agents/decisions': ok({ day: null, days: [], rows: [], looked_at: 0, tradable: 0, cost_usd: 0 }),
    'GET /backtests/': runList([RUNS.bt_empty, RUNS.bt_running]),
    'GET /backtests/scorecard': ok({ day: '2026-12-21', days: ['2026-12-21'], upto: ['2026-12-21'], rows: [] }),
    'GET /backtests/bt_empty': ok(RUNS.bt_empty),
    'GET /backtests/bt_running': ok(RUNS.bt_running),
    'GET /watchlist/top-trade-rate': ok({ name: 'top-trade-rate', symbols: ['TSLA', 'NVDA'] }),
    'GET /market/depth/active': ok([]),
    'GET /market/quote/*': (r) => quote(r.last),
    'GET /market/history/*': ok(bars),
    'GET /market/depth/*': (r) => ok(book(r.last)),
    'GET /positions/hedge/*': (r) =>
      ok({
        symbol: r.last, quantity: 250, price: 200, value: 50000, days: 251, vol: 0.25, var95: 1300,
        stop: { method: '2 x ATR(14)', multiple: 2, atr: 5, price: 190, distance_pct: 0.05, max_loss: 2500, action: 'SELL', quantity: 250 },
        hedges: [{ etf: 'VOO', beta: 0.6, corr: 0.7, etf_price: 500, shares: -60, action: 'SELL', notional: 30000, variance_cut: 0.49, observations: 250 }],
      }),
    'GET /options/strategies': ok({ strategies: [CREDIT, DEBIT].map((s) => ({ name: s.strategy, title: s.title, bias: 'bullish', target_dte: 30, notes: 'Notes', with_shares: false, shares_side: 1, legs: [] })) }),
    'GET /options/regime/*': (r) => ok({ symbol: r.last, trend: 'uptrend', direction_score: 3, volatility: 'normal', vol_rank_source: 'iv', squeeze: false, close: 200, indicators: {}, recommendation: { strategy: 'bull_call_spread', alternatives: [], rationale: 'Because' } }),
    'GET /options/chain/*': (r) => ok({ symbol: r.last, multiplier: '100', expirations: [EXPIRY], strikes: [200, 210] }),
    'GET /options/quotes/*': (r) => ok({ symbol: r.last, underlying_price: 200, options: [{ ...leg('BUY', 200, 'C', 5.2) }, { ...leg('SELL', 210, 'C', 2.0) }] }),
    'POST /options/strategy/preview': (r) => ok({ auto: DEBIT, bull_put_spread: CREDIT, protective_put: PUT }[r.body.strategy]),
    'POST /options/order/preview': ok(LEGS),
  }
}

/** Opens the dashboard on the simulated backend. `over`: answers to change ("METHOD /path", or
 * "/path/*" for any last segment) as `ok(data)`, `fail(status, detail)`, OFFLINE or a function of the
 * request (may be async). Returns the backend: `on(key, answer)` changes one later, `sent` lists every
 * request that isn't a GET. */
export async function openDesk(page, over = {}) {
  const backend = {
    answers: { ...answers(), ...over },
    sent: [],
    reads: [],
    unplanned: [],
    errors: [],
    on(key, answer) {
      this.answers[key] = answer
    },
    /** The requests that change something (previews left out). */
    get actions() {
      return this.sent.filter((r) => !r.path.endsWith('/preview'))
    },
  }
  test.info().backend = backend
  page.on('pageerror', (e) => backend.errors.push(String(e)))
  await page.route(
    (url) => url.hostname !== 'localhost',
    (route) => route.fulfill({ status: 200, contentType: 'text/css', body: '' }), // web fonts: nothing leaves the machine
  )
  await page.route(
    (url) => url.pathname.startsWith('/api/'),
    async (route) => {
      const req = route.request()
      const url = new URL(req.url())
      const path = url.pathname.slice(4)
      const method = req.method()
      const r = { method, path: path + url.search, body: req.postDataJSON(), ref: req.headers()['x-order-ref'] ?? null, last: decodeURIComponent(path.split('/').pop()) }
      if (method === 'GET') backend.reads.push(r.path)
      else backend.sent.push(r)
      let a = backend.answers[`${method} ${path}`] ?? backend.answers[`${method} ${path.replace(/[^/]+$/, '*')}`]
      if (typeof a === 'function') a = await a(r)
      if (!a) {
        backend.unplanned.push(`${method} ${r.path}`)
        a = fail(501, `not simulated: ${method} ${r.path}`)
      }
      if (a.offline) return route.abort('connectionrefused')
      return route.fulfill({ status: a.status, contentType: 'application/json', body: JSON.stringify(a.body) })
    },
  )
  await page.goto('/')
  await expect(page.getByText('Net liquidation')).toBeVisible()
  return backend
}

/** After each test: the page asked for nothing the simulated backend doesn't know, and didn't break. */
export async function checkDesk() {
  const backend = test.info().backend
  expect(backend?.unplanned ?? [], 'calls the simulated backend has no answer for').toEqual([])
  expect(backend?.errors ?? [], 'page errors').toEqual([])
}

/** Exactly the named requests (requests.json) went out, in order, tagged as the dashboard's. */
export async function expectSent(backend, ...names) {
  const want = names.map((n) => {
    expect(REQUESTS, `requests.json has "${n}"`).toHaveProperty([n])
    return { ...REQUESTS[n], ref: 'manual:dashboard' }
  })
  await expect.poll(() => backend.sent.length).toBeGreaterThanOrEqual(want.length)
  expect(backend.sent.map(({ method, path, body, ref }) => ({ method, path, body, ref }))).toEqual(want)
}

export const card = (page, title) => page.locator('section').filter({ has: page.getByRole('heading', { name: title, level: 2 }) }).last()
export const toast = (page, text) => expect(page.locator('[aria-live="polite"]')).toContainText(text)
