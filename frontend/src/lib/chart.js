import { useEffect, useState } from 'react'

/** About `n` round tick values covering [lo, hi]. */
export function ticks(lo, hi, n) {
  const span = hi - lo || 1
  const raw = span / n
  const mag = 10 ** Math.floor(Math.log10(raw))
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw)
  const out = []
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(Math.round(v * 1e6) / 1e6)
  return out
}

/**
 * [ref, width]: the measured width of the element the (callback) ref is put
 * on, also when that element only mounts later (after a loading state).
 */
export function useWidth(min = 280) {
  const [el, setEl] = useState(null)
  const [width, setWidth] = useState(520)
  useEffect(() => {
    if (!el) return
    const ro = new ResizeObserver(([e]) => setWidth(Math.max(min, e.contentRect.width)))
    ro.observe(el)
    return () => ro.disconnect()
  }, [el, min])
  return [setEl, width]
}

const NY = 'America/New_York'
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

/** New York date "2026-11-13" of an ISO time or epoch ms. */
export const dayOf = (t) => new Date(t).toLocaleDateString('en-CA', { timeZone: NY })

/** "2026-11-13" -> "Nov 13". */
export const shortDay = (day) => (day ? `${MONTHS[Number(day.slice(5, 7)) - 1]} ${Number(day.slice(8, 10))}` : '—')

/** New York clock time "09:41" of an ISO time or epoch ms. */
export const timeET = (t) =>
  t ? new Date(t).toLocaleTimeString('en-US', { timeZone: NY, hourCycle: 'h23', hour: '2-digit', minute: '2-digit' }) : '—'

/** Chart intervals: the backend's bar size and how far back to load. */
export const INTERVALS = [
  { key: '1m', label: '1m', barSize: '1 min', duration: '1 D', seconds: 60 },
  { key: '5m', label: '5m', barSize: '5 mins', duration: '3 D', seconds: 300 },
  { key: '15m', label: '15m', barSize: '15 mins', duration: '1 W', seconds: 900 },
  { key: '1h', label: '1h', barSize: '1 hour', duration: '1 M', seconds: 3600 },
  { key: '1D', label: '1D', barSize: '1 day', duration: '1 Y', seconds: null },
]

