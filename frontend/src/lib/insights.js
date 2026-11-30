// Derived, trader-facing views over the raw backend data.

const WORKING = new Set(['PendingSubmit', 'ApiPending', 'PreSubmitted', 'Submitted'])
// FIX PEGGED: how IB reports an adjustable stop once its trigger turned it into a trail.
const PROTECTIVE = new Set(['STP', 'STP LMT', 'TRAIL', 'TRAIL LIMIT', 'FIX PEGGED'])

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
    covered,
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
      // stopExpected false: the algo holds it without a broker stop by design
      map[s] ??= { key: a.key, title: a.title, running: a.running, shares, stopExpected: a.protection?.[s]?.expected }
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

// Index ETFs the Protect card hedges with. Not SPY / QQQ: the algos trade
// those, and IB nets an account's shares, so a manual SPY short would offset
// an algo's fills. Any manual position in these counts as a hedge leg first.
export const HEDGE_ETFS = ['VOO', 'QQQM']
const BETA_COVERED = 0.8 // a hedge leg at least this share of the suggested size counts

/** Shares of a stock position that long options on it insure: long puts
 * for a long position, long calls for a short one (contracts x multiplier). */
export function optionCover(position, optionRows = []) {
  const right = position.position > 0 ? 'P' : 'C'
  return optionRows
    .filter((o) => o.symbol === position.symbol && o.right === right && o.position > 0)
    .reduce((a, o) => a + o.position * (Number(o.multiplier) || 100), 0)
}

/**
 * Which positions a manual VOO / QQQM position market-hedges. Each held
 * hedge-ETF position is handed out to the positions whose suggested hedge
 * (`hedges[symbol]`, from /positions/hedge) has the same sign, best
 * correlation first; a position counts as hedged when it gets at least 80%
 * of its suggested shares. Returns `{ covered: {symbol: etf}, legs: Set(etf) }`
 * (legs = ETF positions used as hedges).
 */
export function betaCover(candidates, hedges, rows) {
  const left = {}
  for (const r of rows) if (HEDGE_ETFS.includes(r.symbol)) left[r.symbol] = r.position
  const covered = {}
  const legs = new Set()
  for (const c of [...candidates].sort((a, b) => a.symbol.localeCompare(b.symbol))) {
    const options = (hedges[c.symbol]?.hedges ?? []).filter((h) => h.shares).sort((a, b) => b.corr - a.corr)
    for (const h of options) {
      const held = left[h.etf] ?? 0
      if (Math.sign(held) !== Math.sign(h.shares)) continue
      const used = Math.sign(h.shares) * Math.min(Math.abs(held), Math.abs(h.shares))
      if (Math.abs(used) >= BETA_COVERED * Math.abs(h.shares)) {
        covered[c.symbol] = h.etf
        left[h.etf] = held - used
        legs.add(h.etf)
        break
      }
    }
  }
  return { covered, legs }
}

/**
 * A position's protection with every kind of hedge counted: stops / trails
 * (`protectionFor`), long puts or calls on it, a market hedge in a hedge
 * ETF, or being that hedge leg itself. Status: full | partial | hedged
 * (market-hedged: risk cut, loss not capped) | leg | none.
 */
export function withHedges(protection, size, optionShares, betaEtf, isLeg) {
  if (isLeg) return { ...protection, status: 'leg' }
  const covered = (protection.covered || 0) + optionShares
  if (covered >= size) return { ...protection, status: 'full', covered, option: optionShares > 0 }
  if (betaEtf) return { ...protection, status: 'hedged', covered, hedgeEtf: betaEtf }
  return { ...protection, status: covered > 0 ? 'partial' : 'none', covered, option: optionShares > 0 }
}

