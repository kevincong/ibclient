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
      isStock(o) &&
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

/**
 * symbol -> algo (title/key/running/shares) that owns it: each algo's
 * ownership ledger of the positions it opened and still holds. Anything not
 * listed was placed by hand (dashboard / Claude app) or predates the ledgers.
 */
export function algoAttribution(algos = []) {
  const map = {}
  for (const a of algos) {
    for (const [s, shares] of Object.entries(a.owned ?? {})) {
      map[s] ??= { key: a.key, title: a.title, running: a.running, shares }
    }
  }
  return map
}

/** Rows without a secType (older backends) are stock. */
export const isStock = (row) => (row.secType ?? 'STK') === 'STK'

/**
 * Stock positions only. An option on the same underlying shares its symbol
 * but is a different instrument: it must not be shown, protected or closed
 * as the stock (closing by symbol trades the shares).
 */
export const holdings = (positions = []) => positions.filter((p) => p.position && isStock(p))

export const optionHoldings = (positions = []) =>
  positions
    .filter((p) => p.position && p.secType === 'OPT')
    .sort((a, b) => a.symbol.localeCompare(b.symbol) || (a.expiry ?? '').localeCompare(b.expiry ?? '') || a.strike - b.strike)
