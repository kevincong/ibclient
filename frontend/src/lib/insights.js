// Derived, trader-facing views over the raw backend data.

const WORKING = new Set(['PendingSubmit', 'ApiPending', 'PreSubmitted', 'Submitted'])
const PROTECTIVE = new Set(['STP', 'STP LMT', 'TRAIL', 'TRAIL LIMIT'])

/**
 * Account-summary rows summed by tag across accounts, in the account's base
 * currency (the currency NetLiquidation is reported in; IBKR also sends
 * per-currency rows that must not be added to it). `usdRate` converts USD,
 * the currency of US stock positions, into that base currency.
 */
export function accountTotals(rows = []) {
  const base = rows.find((r) => r.tag === 'NetLiquidation')?.currency ?? 'USD'
  const totals = {}
  for (const r of rows) {
    if (r.tag === 'ExchangeRate' || r.currency !== base) continue
    totals[r.tag] = (totals[r.tag] || 0) + (r.value || 0)
  }
  const usdRow = rows.find((r) => r.tag === 'ExchangeRate' && r.currency === 'USD')
  const usdRate = base === 'USD' ? 1 : usdRow?.value || null
  return { base, usdRate, totals }
}

export function pnlTotals(rows = []) {
  const sum = (k) => {
    const vals = rows.map((r) => r[k]).filter((v) => typeof v === 'number')
    return vals.length ? vals.reduce((a, b) => a + b, 0) : null
  }
  return { daily: sum('dailyPnL'), unrealized: sum('unrealizedPnL'), realized: sum('realizedPnL') }
}

/**
 * Per-symbol protection from working exit-side stop/trail orders: the algos'
 * contract is "every position has a protective stop", so a position without
 * one is the most important thing a trader can be told.
 */
export function protectionFor(position, openOrders = []) {
  const long = position.position > 0
  const size = Math.abs(position.position)
  const px = position.marketPrice
  const stops = openOrders.filter(
    (o) =>
      o.symbol === position.symbol &&
      o.action === (long ? 'SELL' : 'BUY') &&
      PROTECTIVE.has(o.orderType) &&
      WORKING.has(o.status),
  )
  const covered = stops.reduce((a, o) => a + (o.remaining || o.quantity || 0), 0)
  const levels = stops
    .map((o) => (o.orderType.startsWith('TRAIL') ? o.trailStopPrice : o.auxPrice))
    .filter((v) => typeof v === 'number' && v > 0)
  // Nearest stop to the market (the one that fires first).
  const level = levels.length ? (long ? Math.max(...levels) : Math.min(...levels)) : null
  const distance = level && px ? (long ? (px - level) / px : (level - px) / px) : null
  const riskToStop = level && px ? Math.max(0, (long ? px - level : level - px)) * Math.min(size, covered) : null
  return {
    status: covered <= 0 ? 'none' : covered < size ? 'partial' : 'full',
    kind: stops[0]?.orderType ?? null,
    level,
    distance,
    riskToStop,
    trailing: stops.some((o) => o.orderType.startsWith('TRAIL')),
  }
}

const RECENT_MS = 24 * 3600 * 1000

/**
 * symbol -> algo (title/key/running) whose latest run filled that symbol.
 * Only running or recently active algos count: an old run's fills say nothing
 * about who holds a position today.
 */
export function algoAttribution(algos = []) {
  const map = {}
  const now = Date.now()
  const recent = (a) => a.running || now - new Date(a.last_run?.last_activity ?? 0).getTime() < RECENT_MS
  // Running algos win over stopped ones; earlier entries otherwise.
  const ordered = algos.filter(recent).sort((a, b) => Number(b.running) - Number(a.running))
  for (const a of ordered) {
    for (const s of a.last_run?.symbols ?? []) map[s] ??= { key: a.key, title: a.title, running: a.running }
  }
  return map
}

export const holdings = (positions = []) => positions.filter((p) => p.position)
