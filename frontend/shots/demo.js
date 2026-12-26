// One made-up trading day for the repository's pictures: invented prices, positions and results, in the shapes
// the backend answers with. Nothing here comes from an account or from market data.
import { readFileSync } from 'node:fs'

export const NOW = '2026-12-10T10:52:40-05:00'
const DAY = '2026-12-10'
const EXPIRY = '20270115'
const ok = (data) => ({ success: true, data })

/** Numbers that look random and are the same every time. */
function dice(seed) {
  let a = seed
  const next = () => {
    a = (a + 0x6d2b79f5) | 0
    let t = Math.imul(a ^ (a >>> 15), 1 | a)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
  const normal = () => Math.sqrt(-2 * Math.log(1 - next())) * Math.cos(2 * Math.PI * next())
  return { next, normal, pick: (list) => list[Math.floor(next() * list.length)] }
}
const round = (v, digits = 2) => Number(v.toFixed(digits))

// --- the chart: a quiet pre-market, a shake-out at the open, a breakout ---

const PATH = [[0, 226.6], [35, 227.3], [70, 226.7], [90, 227.1], [94, 225.5], [103, 226.2], [111, 227.9], [116, 227.4], [127, 229.8], [139, 228.9], [152, 230.7], [161, 230.1], [172, 231.42]]
const along = (path, i) => {
  const k = Math.max(1, path.findIndex(([x]) => x >= i))
  const [[x0, y0], [x1, y1]] = [path[k - 1], path[k]]
  return y0 + ((y1 - y0) * (i - x0)) / (x1 - x0)
}

function chartBars(scale = 1) {
  const d = dice(11)
  const start = new Date(`${DAY}T08:00:00-05:00`).getTime()
  const bars = []
  let open = PATH[0][1]
  for (let i = 0; i <= 172; i++) {
    const rth = i >= 90
    const noise = rth ? 0.1 + 0.22 * Math.exp(-(i - 90) / 14) : 0.045
    const close = i === 172 ? 231.42 : along(PATH, i) + d.normal() * noise
    const wick = () => Math.abs(d.normal()) * noise * 0.9
    const volume = rth ? 210_000 + 900_000 * Math.exp(-(i - 90) / 9) : 9_000
    bars.push({
      date: new Date(start + i * 60_000).toISOString(),
      open: round(open * scale), high: round((Math.max(open, close) + wick()) * scale), low: round((Math.min(open, close) - wick()) * scale), close: round(close * scale),
      volume: Math.round(volume * (0.6 + 0.8 * d.next())),
    })
    open = close
  }
  return bars
}

// --- the account ---

const position = (symbol, shares, avg, last, over = {}) => ({
  symbol, secType: 'STK', conId: symbol.length * 1000 + Math.abs(shares), position: shares, avgCost: avg, marketPrice: last, marketValue: round(shares * last),
  unrealizedPNL: round(shares * (last - avg)), realizedPNL: 0, ...over,
})
const POSITIONS = [
  position('NVDA', 13, 228.12, 231.42),
  position('AAPL', 60, 268.4, 270.15),
  position('HOOD', 19, 118.46, 117.92),
  position('SNDK', -5, 412.3, 409.85),
  position('UUUU', -180, 8.34, 8.21),
  position('SOXL', 22, 44.1, 43.76),
  position('SPY', 1, 612, 655, { secType: 'OPT', conId: 9001, marketValue: 655, unrealizedPNL: 43, expiry: EXPIRY, strike: 735, right: 'C', multiplier: '100', marketPrice: 6.55 }),
  position('SPY', -1, 318, 342, { secType: 'OPT', conId: 9002, marketValue: -342, unrealizedPNL: -24, expiry: EXPIRY, strike: 750, right: 'C', multiplier: '100', marketPrice: 3.42 }),
]
const stop = (orderId, symbol, action, quantity, level, ref, over = {}) => ({
  orderId, symbol, secType: 'STK', action, orderType: 'STP', quantity, filled: 0, remaining: quantity, auxPrice: level, tif: 'DAY', status: 'PreSubmitted', orderRef: ref, ...over,
})
const ORDERS = [
  stop(61, 'NVDA', 'SELL', 13, 226.55, 'algo:orb'),
  stop(62, 'AAPL', 'SELL', 60, null, 'manual:dashboard', { orderType: 'TRAIL', trailStopPrice: 265.8, trailingPercent: 1.75, tif: 'GTC' }),
  stop(63, 'HOOD', 'SELL', 19, 114.9, 'algo:gap_continuation'),
  stop(64, 'SNDK', 'BUY', 5, 411.95, 'algo:top_trade_rate'),
  stop(65, 'UUUU', 'BUY', 180, 8.82, 'algo:gap_continuation'),
  stop(66, 'SOXL', 'SELL', 22, 39.69, 'algo:soxl_soxs', { orderType: 'STP LMT', limitPrice: 38.9, tif: 'GTC' }),
  { orderId: 67, symbol: 'KO', secType: 'STK', action: 'BUY', orderType: 'LMT', quantity: 40, filled: 0, remaining: 40, limitPrice: 71.2, tif: 'DAY', status: 'Submitted', orderRef: 'manual:dashboard' },
]
const fill = (minute, symbol, side, shares, at, ref, realized = null) => ({
  execId: `${symbol}${minute}`, time: new Date(new Date(`${DAY}T09:30:00-05:00`).getTime() + minute * 60_000).toISOString(), symbol, secType: 'STK', side, shares, price: at, orderId: minute,
  orderRef: ref, commission: 1, realizedPNL: realized,
})
const FILLS = [
  fill(3, 'TSLA', 'BOT', 4, 388.4, 'algo:top_trade_rate'), fill(9, 'TSLA', 'SLD', 4, 390.1, 'algo:top_trade_rate', 4.8),
  fill(14, 'COIN', 'SLD', 5, 301.6, 'algo:top_trade_rate'), fill(22, 'COIN', 'BOT', 5, 303.1, 'algo:top_trade_rate', -9.5),
  fill(23, 'NVDA', 'BOT', 13, 228.12, 'algo:orb'), fill(30, 'HOOD', 'BOT', 19, 118.46, 'algo:gap_continuation'), fill(30, 'UUUU', 'SLD', 180, 8.34, 'algo:gap_continuation'),
  fill(30, 'SOXL', 'BOT', 22, 44.1, 'algo:soxl_soxs'),
  fill(71, 'SNDK', 'SLD', 5, 412.3, 'algo:top_trade_rate'),
].reverse()

// --- the book ---

const EXCHANGES = ['ARCA', 'NASDAQ', 'EDGX', 'BATS', 'IEX', 'MEMX', 'NYSE', 'BYX']
function book(symbol) {
  const d = dice(5)
  const side = (first, step, heavy) =>
    Array.from({ length: 10 }, (_, i) => ({
      price: round(first + i * step), size: Math.round((heavy * (1.5 + 0.55 * i) * (0.5 + d.next())) / 0.1) * 10, exchange: EXCHANGES[Math.floor(d.next() * EXCHANGES.length)],
    }))
  return { symbol, bids: side(231.41, -0.01, 26), asks: side(231.43, 0.01, 11), mid: 231.42, spread: 0.02, spread_pct: 0.00009, imbalance: 0.52, microprice: 231.426, age_s: 0.3 }
}
const ACTIVE = [
  { symbol: 'NVDA', age_s: 412, smart_depth: true, readers: { 'algo:top_trade_rate': 0.6, 'algo:book_recorder': 0.4 } },
  { symbol: 'SPY', age_s: 4960, smart_depth: true, readers: { 'algo:order_flow_imbalance': 1.2 } },
  { symbol: 'SNDK', age_s: 95, smart_depth: true, readers: { 'algo:book_recorder': 0.7 } },
]

// --- options: a bull call spread, priced with Black-Scholes ---

const cdf = (x) => {
  const t = 1 / (1 + 0.2316419 * Math.abs(x))
  const p = 0.3989423 * Math.exp((-x * x) / 2) * t * (0.3193815 + t * (-0.3565638 + t * (1.781478 + t * (-1.821256 + t * 1.330274))))
  return x > 0 ? 1 - p : p
}
const SPOT = 231.42
const IV = 0.38
function call(strike) {
  const t = 36 / 365
  const d1 = (Math.log(SPOT / strike) + (0.04 + (IV * IV) / 2) * t) / (IV * Math.sqrt(t))
  return { mid: SPOT * cdf(d1) - strike * Math.exp(-0.04 * t) * cdf(d1 - IV * Math.sqrt(t)), delta: cdf(d1) }
}
const leg = (action, strike) => {
  const { mid, delta } = call(strike)
  return { action, ratio: 1, right: 'C', strike, expiry: EXPIRY, bid: round(mid - 0.05), ask: round(mid + 0.05), mid: round(mid), iv: IV, delta: round(delta), greeks_source: 'ib', data_type: 'live' }
}
function spread(quantity) {
  const legs = [leg('BUY', 230), leg('SELL', 250)]
  const net = round(legs[0].mid - legs[1].mid)
  const at = (price) => round(100 * (Math.max(0, price - 230) - Math.max(0, price - 250) - net))
  return {
    symbol: 'NVDA', underlying_price: SPOT, quantity, multiplier: 100, legs, net_mid: net, net_natural: round(net + 0.1), live: true, warnings: [], strategy: 'bull_call_spread', title: 'Bull call spread',
    position_greeks: { delta: 24.6, gamma: 0.3, theta: -5.1, vega: 6.2 },
    risk: { max_profit: at(260), max_loss: -at(200), breakevens: [round(230 + net)], pop: 0.43, curve: [205, 215, 225, 230, 230 + net, 240, 250, 260, 270].map((p) => [round(p), at(p)]) },
  }
}
const REGIME = {
  symbol: 'NVDA', trend: 'uptrend', direction_score: 3, volatility: 'low', vol_rank_source: 'iv', squeeze: false, close: SPOT,
  indicators: { adx: 27, iv: IV, hv20: 0.41, roc20: 0.062, iv_rank: 22 },
  recommendation: { strategy: 'bull_call_spread', alternatives: ['long_call', 'bull_put_spread'], with_shares: 'collar', rationale: 'Uptrend with cheap premium: buy a call spread, so time and volatility cost less than a call alone.' },
}
const CATALOG = [['bull_call_spread', 'Bull call spread'], ['long_call', 'Long call'], ['bull_put_spread', 'Bull put spread'], ['iron_condor', 'Iron condor'], ['collar', 'Collar']]

// --- the algos, with the verdicts of the real registry ---

const ALGOS = JSON.parse(readFileSync(new URL('./algos.json', import.meta.url), 'utf8')).map((a, i) => {
  const d = dice(100 + i)
  const owned = {}
  for (const p of POSITIONS)
    if (p.secType === 'STK') {
      const holder = { NVDA: 'orb', HOOD: 'gap_continuation', UUUU: 'gap_continuation', SNDK: 'top_trade_rate', SOXL: 'soxl_soxs' }[p.symbol]
      if (holder === a.key) owned[p.symbol] = p.position
    }
  const covered = Object.fromEntries(Object.entries(owned).map(([s, n]) => [s, { expected: true, status: 'ok', shares: n, covered: Math.abs(n), orders: [] }]))
  const running = a.key !== 'agent_desk'
  const n = { top_trade_rate: [5, 5, 2], orb: [1, 1, 0], gap_continuation: [2, 2, 0], soxl_soxs: [1, 1, 0] }[a.key] ?? [0, 0, 0]
  const line = {
    top_trade_rate: '[SNDK] entered SHORT 5 @ 412.30 (stop 416.80)', orb: '[NVDA] filled 13 @ 228.12 | stop @ 226.55', gap_continuation: '[UUUU] filled 180 @ 8.34 | stop @ 8.82',
    vwap_reversion: '[SPY] stop 688.41 -> 689.75 (VWAP)', order_flow_imbalance: '[SPY] imbalance +0.18, microprice inside the spread', news_sentiment: '[NVDA] score +0.10: no trade', soxl_soxs: '[SOXL] signal: QQQ -0.84% yesterday, 43.52 -> 44.06 by 10:00',
    etf_dual_momentum: 'holding SCHX; next decision at 15:40', rsi_pullback: 'RSI2 of 34 ETFs between 31 and 88: nothing under 10', low_close_rebound: 'SPY closed 2026-12-08 at 63% of its range, VIX 16.85: no trade today', month_end_treasury: 'next entry 2026-12-28 in the closing auction', pairs_stat_arb: '[EWA:EWC] z -1.12: waiting for 2',
    option_regime: '[QQQ] uptrend, premium cheap: bull call spread is $41 too dear', book_recorder: 'NVDA, SNDK, COIN: 1 book a second', quote_recorder: '6 symbols every 5 s, 5 held ones every second', tick_recorder: 'SPY, QQQ: 2.1M ticks today',
    scan_recorder: '61 scans saved', memory_recorder: '58% free', discord_notifier: 'posted to fills: SNDK SELL 5 @ 412.30',
  }[a.key]
  return {
    active_sessions: null, run_env: {}, running, pid: running ? 4100 + i : null, owned, protection: covered, run_env_stale: {}, code_stale: [], ...a,
    recording: a.trades === false && a.key !== 'discord_notifier' ? { last_write: new Date(new Date(NOW).getTime() - 2000).toISOString(), age_s: 2, expected: true, stale: false } : undefined,
    last_run: running && {
      started_at: `${DAY}T08:55:00-05:00`, last_activity: new Date(new Date(NOW).getTime() - 1000 * (4 + Math.floor(d.next() * 50))).toISOString(), realized: a.key === 'top_trade_rate' ? -4.7 : 0,
      counts: { order: n[0], fill: n[1], exit: n[2], error: 0 }, last_line: { text: line, kind: 'info' },
    },
  }
})

// --- a backtest that, like the real ones, doesn't end rich ---

function trades() {
  const d = dice(29)
  const days = ['11-09', '11-10', '11-11', '11-12', '11-13', '11-16', '11-17', '11-18', '11-19', '11-20', '11-23', '11-24', '11-25', '11-30', '12-01', '12-02', '12-03', '12-04']
  const names = [['NVDA', 228], ['TSLA', 390], ['AMD', 214], ['MU', 243], ['COIN', 302], ['PLTR', 176]]
  return days.flatMap((day, n) =>
    Array.from({ length: 6 }, (_, i) => {
      const [symbol, base] = names[Math.floor(d.next() * names.length)]
      const side = d.next() < 0.6 ? 'long' : 'short'
      const entry = round(base * (1 + d.normal() * 0.01))
      const shares = Math.max(1, Math.round(1500 / entry))
      const win = d.next() < (n < 8 ? 0.55 : 0.41)
      const pnl = round(win ? 5 + 26 * d.next() : -5 - 15 * d.next())
      const start = new Date(`2026-${day}T09:36:00-05:00`).getTime() + (i * 55 + Math.floor(d.next() * 40)) * 60_000
      const minutes = 4 + Math.floor(d.next() * 45)
      return {
        symbol, side, shares, entry_time: new Date(start).toISOString(), exit_time: new Date(start + minutes * 60_000).toISOString(), entry_price: entry,
        exit_price: round(entry + ((side === 'long' ? 1 : -1) * (pnl + 2)) / shares), pnl, fees: 2, exit_type: win ? 'TRAIL' : d.pick(['STP', 'STP', 'MKT']), minutes, ref: 'algo:top_trade_rate',
      }
    }),
  )
}
const TRADES = trades()
const sum = (rows, f = (t) => t.pnl) => round(rows.reduce((a, t) => a + f(t), 0))
const group = (keep) => ({ pnl: sum(TRADES.filter(keep)), trades: TRADES.filter(keep).length })
const DAILY = Object.fromEntries([...new Set(TRADES.map((t) => t.exit_time.slice(0, 10)))].map((day) => [day, sum(TRADES.filter((t) => t.exit_time.startsWith(day)))]))
const drawdown = () => {
  let equity = 0
  let peak = 0
  let worst = 0
  for (const t of TRADES) {
    equity += t.pnl
    peak = Math.max(peak, equity)
    worst = Math.max(worst, peak - equity)
  }
  return round(worst)
}
const wins = TRADES.filter((t) => t.pnl > 0)
const losses = TRADES.filter((t) => t.pnl <= 0)
const RUN = {
  id: 'top_trade_rate_run_20261207_184200', kind: 'run', algo: 'top_trade_rate', status: 'done', started: '2026-12-07T18:42:00', source: 'dashboard', overrides: { 'sim.edge': 0.05 }, set: ['sim.edge=0.05'], grid: [],
  from: '2026-11-09', to: '2026-12-04', combos: null, errors: [], console: [], trades: TRADES, headline: { net_pnl: sum(TRADES), trades: TRADES.length },
  summary: {
    net_pnl: sum(TRADES), fees: TRADES.length * 2, trades: TRADES.length, win_rate: wins.length / TRADES.length, avg_minutes: 24, profit_factor: round(sum(wins) / -sum(losses)), avg_trade: round(sum(TRADES) / TRADES.length),
    avg_win: round(sum(wins) / wins.length), avg_loss: round(sum(losses) / losses.length), max_drawdown: drawdown(), best_day: Math.max(...Object.values(DAILY)), worst_day: Math.min(...Object.values(DAILY)),
    days_traded: Object.keys(DAILY).length, sharpe: null, daily_pnl: DAILY, open_positions: 0, open_pnl: 0,
    exits: { TRAIL: group((t) => t.exit_type === 'TRAIL'), STP: group((t) => t.exit_type === 'STP'), MKT: group((t) => t.exit_type === 'MKT') },
    long: group((t) => t.side === 'long'), short: group((t) => t.side === 'short'),
  },
}
const older = (id, algo, started, net, count, over = {}) => ({ ...RUN, id, algo, started, trades: undefined, summary: undefined, headline: { net_pnl: net, trades: count }, ...over })
const RUNS = [
  RUN,
  older('gap_sweep', 'gap_continuation', '2026-12-06T21:10:00', 61.4, 84, { kind: 'sweep', combos: 12 }),
  older('orb_run', 'orb', '2026-12-05T17:20:00', -96.12, 41),
  older('vwap_run', 'vwap_reversion', '2026-12-04T19:05:00', -38.5, 33),
  older('soxl_run', 'soxl_soxs', '2026-12-03T18:30:00', -142.77, 58),
]
/** The minute bars around a trade, through its entry and exit price. */
function tradeBars(symbol, url) {
  const from = new Date(url.searchParams.get('start')).getTime()
  const to = new Date(url.searchParams.get('end')).getTime()
  const trade = TRADES.find((t) => t.symbol === symbol && new Date(t.entry_time).getTime() >= from && new Date(t.exit_time).getTime() <= to)
  if (!trade) return { symbol, minutes: 1, bars: [] }
  const d = dice(77)
  const [a, b] = [trade.entry_time, trade.exit_time].map((t) => new Date(t).getTime())
  const path = [[from, trade.entry_price * 0.996], [a, trade.entry_price], [b, trade.exit_price], [to, trade.exit_price * 1.002]]
  const bars = []
  let open = path[0][1]
  for (let t = from; t <= to; t += 60_000) {
    const close = along(path, t) + d.normal() * trade.entry_price * 0.0004
    bars.push([t / 1000, open, Math.max(open, close) * 1.0003, Math.min(open, close) * 0.9997, close, 1000])
    open = close
  }
  return { symbol, minutes: 1, bars }
}

const NEWS = [
  ['KBH', 'KB HOME: financial results', 'passed', 'down', 0.56, 3, 'Orders fell 24% and the outlook points to roughly break-even homebuilding, but it has been public for hours and the stock is already down.', 1.9],
  ['HUBG', 'Hub Group, Inc.: a change of auditor', 'passed', 'down', 0.55, 5, "The auditor's resignation over governance concerns leans negative, yet the stock is down 16% today and can't be sold short.", 2.2],
  ['NUAI', 'New ERA Energy & Digital, Inc.: a material agreement', 'opened', 'up', 0.62, 5, 'A binding 15-year lease with a funded first phase; the stock is up 6% on 5.7 times its normal volume, less than a contract of this size deserves.', 2.6],
  ['BWXT', 'BWX Technologies, Inc.: other events', 'passed', 'up', 0.53, 10, 'The new buyback is about 3% of the company: mildly supportive, and the market has seen it.', 1.7],
]
const DECISIONS = {
  day: DAY, days: ['2026-12-09', DAY], looked_at: 188, tradable: 71, cost_usd: 0.42,
  rows: NEWS.map(([symbol, title, said, direction, chance, days, reason, cents], i) => ({
    id: String(i), time: `${DAY}T10:${41 - i * 3}:12-05:00`, kind: 'news', symbol, title, said, reason, direction, chance, days, first_look: null, refused: [], ended: null, cost_usd: cents / 100,
    result: said === 'opened' ? { shares: 71, average_price: 9.42, stop: 8.71, close_by: '2026-12-17' } : null,
  })),
}

const SCORES = [
  ['top_trade_rate', 41, -52.18, 612, -884.4, 1180], ['orb', 6, 12.4, 74, -61.9, 148], ['gap_continuation', 5, 88.1, 61, 143.2, 140], ['order_flow_imbalance', 9, -14.6, 131, -212.6, 262],
  ['soxl_soxs', 1, 27.4, 9, 71.3, 18], ['pairs_stat_arb', 1, 9.8, 39, 118.5, 96], ['vwap_reversion', 0, 0, 12, 6.2, 24], ['news_sentiment', 0, 0, 5, -8.8, 10],
].map(([algo, count, net, all, allNet, fees]) => ({
  algo, trades: count, net, fees: count * 2, all_trades: all, all_net: allNet, all_fees: fees, by_hand: 0, excluded: 0, dropped: [], open: [], expectation: { net_per_trade: -1.1 },
  checks: [{ status: 'OK', text: 'real net per trade' }, { status: algo === 'order_flow_imbalance' ? 'OUTSIDE' : 'OK', text: 'real trades per day' }],
}))

const QUOTES = Object.fromEntries(POSITIONS.filter((p) => p.secType === 'STK').map((p) => [p.symbol, p.marketPrice]))

/** The answer to a request of the dashboard, or undefined. */
export function answer(method, url, body) {
  const path = url.pathname.replace(/^\/api/, '')
  const last = decodeURIComponent(path.split('/').pop())
  if (path === '/health')
    return {
      status: 'healthy', ib_connected: true, ib_server_connected: true, mode: 'paper_trading', session: 'RTH', market_data: { live: true, competing_since: null, blocked: [] }, connect_error: null,
      ib_runtime: { since: `${DAY}T00:05:00-05:00`, requests: { opened: 8214, answered: 8213, waiting: 1, timed_out: 0, refused: 0, failed: 0 }, streams: { market_data: 24, depth: 3, tick_by_tick: 2 } },
      portfolio: { synced: true, missing: [], missing_s: 0 },
    }
  if (path === '/account/profile')
    return ok([['NetLiquidation', 100412.55], ['GrossPositionValue', 26944.71], ['BuyingPower', 372840], ['ExcessLiquidity', 91520.4]].map(([tag, value]) => ({ tag, value, currency: 'USD', account: 'DU0' })))
  if (path === '/account/pnl') return ok([{ account: 'DU0', dailyPnL: 180.11, unrealizedPnL: 184.81, realizedPnL: -4.7 }])
  if (path === '/positions/') return ok(POSITIONS)
  if (path === '/orders/open') return ok(ORDERS)
  if (path === '/orders/executions') return ok(FILLS)
  if (path === '/algos/') return ok(ALGOS)
  if (path === '/agents/decisions') return ok(DECISIONS)
  if (path === '/backtests/') return ok({ runs: RUNS, algos: ['top_trade_rate', 'orb', 'gap_continuation'].map((key) => ({ key, multi_day: false })), data: { symbols: Array(212).fill('X'), first_day: '2026-06-01', last_day: '2026-12-09', extended_hours: true } })
  if (path === '/backtests/scorecard') return ok({ day: '2026-12-09', days: ['2026-12-08', '2026-12-09'], upto: ['2026-12-08', '2026-12-09'], rows: SCORES, account: null })
  if (path.startsWith('/backtests/bars/')) return ok(tradeBars(last, url))
  if (path === `/backtests/${RUN.id}`) return ok(RUN)
  if (path === '/watchlist/top-trade-rate') return ok({ name: 'top-trade-rate', symbols: ['TSLA', 'NVDA', 'SNDK', 'AMD', 'PLTR', 'MU', 'COIN', 'INTC', 'SMCI', 'MARA', 'AVGO', 'RKLB', 'IONQ', 'SOFI'] })
  if (path === '/market/depth/active') return ok(ACTIVE)
  if (path.startsWith('/market/depth/')) return ok(book(last))
  if (path.startsWith('/market/quote/')) {
    const px = QUOTES[last] ?? 100
    return ok({ symbol: last, bid: round(px - 0.01), ask: round(px + 0.01), last: px, spread_pct: 0.00009, data_type: 'live', live: true })
  }
  if (path.startsWith('/market/history/')) return ok(chartBars((QUOTES[last] ?? SPOT) / SPOT))
  if (path === '/options/strategies') return ok({ strategies: CATALOG.map(([name, title]) => ({ name, title, bias: 'bullish', target_dte: 35, notes: '', with_shares: name === 'collar', shares_side: 1, legs: [] })) })
  if (path.startsWith('/options/regime/')) return ok({ ...REGIME, symbol: last })
  if (path.startsWith('/options/chain/')) return ok({ symbol: last, multiplier: '100', expirations: [EXPIRY], strikes: [220, 230, 240, 250] })
  if (method === 'POST' && path === '/options/strategy/preview') return ok(spread(body.quantity ?? 1))
  return undefined
}
