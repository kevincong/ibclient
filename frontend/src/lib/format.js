const formatters = {}
function currencyFormat(currency, compact) {
  const key = `${currency}:${compact}`
  formatters[key] ??= new Intl.NumberFormat('en-US', {
    style: 'currency',
    currency,
    minimumFractionDigits: compact ? 0 : 2,
    maximumFractionDigits: compact ? 0 : 2,
  })
  return formatters[key]
}

const isNum = (v) => typeof v === 'number' && Number.isFinite(v)

/** Currency amount; USD unless `currency` is given (account values use the base currency). */
export function money(v, { compact = false, sign = false, currency = 'USD' } = {}) {
  if (!isNum(v)) return '—'
  const s = currencyFormat(currency, compact && Math.abs(v) >= 10000).format(Math.abs(v))
  if (v < 0) return `−${s}`
  return sign && v > 0 ? `+${s}` : s
}

export function pct(v, { digits = 2, sign = false } = {}) {
  if (!isNum(v)) return '—'
  const s = `${Math.abs(v * 100).toFixed(digits)}%`
  if (v < 0) return `−${s}`
  return sign && v > 0 ? `+${s}` : s
}

export function price(v) {
  if (!isNum(v) || v === 0) return '—'
  return v < 1 ? v.toFixed(4) : v.toFixed(2)
}

/** 1.2K / 3.4M: volumes and other counts where digits don't matter. */
export function compact(v) {
  return isNum(v) ? new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 }).format(v) : '—'
}

export function qty(v) {
  if (!isNum(v)) return '—'
  return Number.isInteger(v) ? v.toLocaleString() : v.toFixed(2)
}

/** Tailwind text class for a signed P&L value. */
export const tone = (v) => (!isNum(v) || v === 0 ? 'text-ink-2' : v > 0 ? 'text-gain' : 'text-loss')

export function ago(iso) {
  if (!iso) return '—'
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000)
  if (s < 60) return `${Math.floor(s)}s ago`
  if (s < 3600) return `${Math.floor(s / 60)}m ago`
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`
  return `${Math.floor(s / 86400)}d ago`
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

/** IB expiry "20261218" -> "Dec 18 '26". */
export function expiryLabel(e) {
  if (!e || e.length < 8) return '—'
  return `${MONTHS[Number(e.slice(4, 6)) - 1]} ${Number(e.slice(6, 8))} '${e.slice(2, 4)}`
}

/** Calendar days until an IB expiry date (New York date). */
export function daysTo(e) {
  if (!e || e.length < 8) return null
  const today = new Date().toLocaleDateString('en-CA', { timeZone: 'America/New_York' })
  const [y, m, d] = today.split('-').map(Number)
  const exp = Date.UTC(Number(e.slice(0, 4)), Number(e.slice(4, 6)) - 1, Number(e.slice(6, 8)))
  return Math.round((exp - Date.UTC(y, m - 1, d)) / 86400000)
}

/** "200 C · Dec 18 '26" for an option row / leg (strike, right, expiry). */
export const optionLabel = (o) => `${Number(o.strike)} ${o.right === 'C' ? 'Call' : 'Put'} · ${expiryLabel(o.expiry)}`
