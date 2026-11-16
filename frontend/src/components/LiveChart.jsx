import { useEffect, useMemo, useRef, useState } from 'react'
import { CandlestickSeries, CrosshairMode, HistogramSeries, LineSeries, LineStyle, createChart } from 'lightweight-charts'
import { useHistory, useQuote, useTheme } from '../lib/hooks'
import { compact, price as fmtPrice } from '../lib/format'

const nyParts = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York',
  hourCycle: 'h23',
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
})

/** The library draws times as UTC, so hand it New York wall-clock seconds. */
function nyWallSeconds(ms) {
  const p = Object.fromEntries(nyParts.formatToParts(new Date(ms)).map((x) => [x.type, x.value]))
  return Date.UTC(+p.year, +p.month - 1, +p.day, +p.hour, +p.minute, +p.second) / 1000
}

/** Backend bars -> candles, volume bars and (intraday) the session VWAP. */
function toSeries(bars, interval, colors) {
  const daily = interval.seconds === null
  const candles = []
  const volume = []
  const vwap = []
  let day = null
  let pv = 0
  let vol = 0
  let last = null
  for (const b of bars ?? []) {
    const time = daily ? b.date.slice(0, 10) : nyWallSeconds(new Date(b.date).getTime())
    if (last !== null && time <= last) continue // the library needs strictly increasing times
    last = time
    candles.push({ time, open: b.open, high: b.high, low: b.low, close: b.close })
    volume.push({ time, value: b.volume ?? 0, color: b.close >= b.open ? colors.gainSoft : colors.lossSoft })
    if (!daily) {
      const d = Math.floor(time / 86400)
      if (d !== day) {
        day = d
        pv = 0
        vol = 0
      }
      pv += ((b.high + b.low + b.close) / 3) * (b.volume ?? 0)
      vol += b.volume ?? 0
      if (vol > 0) vwap.push({ time, value: pv / vol })
    }
  }
  return { candles, volume, vwap }
}

function readColors() {
  const css = getComputedStyle(document.documentElement)
  const v = (name) => css.getPropertyValue(name).trim()
  const soft = (hex) => `${hex}55`
  return {
    surface: v('--surface'),
    line: v('--line'),
    ink2: v('--ink-2'),
    ink3: v('--ink-3'),
    gain: v('--gain'),
    loss: v('--loss'),
    accent: v('--accent'),
    warn: v('--warn'),
    gainSoft: soft(v('--gain')),
    lossSoft: soft(v('--loss')),
  }
}

/**
 * Candles from the backend's own IBKR bars, kept current by the live quote:
 * no exchange delay. Volume underneath, session VWAP on intraday intervals,
 * and a dashed line at the open position's average cost.
 */
export default function LiveChart({ symbol, interval, position }) {
  const box = useRef(null)
  const api = useRef(null) // { chart, candles, volume, vwap, last, costLine }
  const theme = useTheme()
  const history = useHistory(symbol, interval)
  const quote = useQuote(symbol)
  const [hover, setHover] = useState(null)
  const colors = useMemo(() => readColors(), [theme]) // eslint-disable-line react-hooks/exhaustive-deps -- re-read on theme change
  const series = useMemo(() => toSeries(history.data, interval, colors), [history.data, interval, colors])

  // The chart itself: built once per mount.
  useEffect(() => {
    const chart = createChart(box.current, {
      autoSize: true,
      crosshair: { mode: CrosshairMode.Normal },
      timeScale: { timeVisible: true, secondsVisible: false, rightOffset: 4 },
    })
    const candles = chart.addSeries(CandlestickSeries, { borderVisible: false })
    const volume = chart.addSeries(HistogramSeries, { priceFormat: { type: 'volume' }, priceScaleId: '', lastValueVisible: false, priceLineVisible: false })
    volume.priceScale().applyOptions({ scaleMargins: { top: 0.84, bottom: 0 } })
    const vwap = chart.addSeries(LineSeries, { lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false })
    chart.subscribeCrosshairMove((param) => {
      const bar = param.time ? param.seriesData.get(candles) : null
      setHover(bar ? { ...bar, volume: param.seriesData.get(volume)?.value, vwap: param.seriesData.get(vwap)?.value } : null)
    })
    api.current = { chart, candles, volume, vwap, last: null, costLine: null, fitted: null }
    return () => {
      chart.remove()
      api.current = null
    }
  }, [])

  // Theme.
  useEffect(() => {
    const a = api.current
    if (!a) return
    a.chart.applyOptions({
      layout: { background: { color: colors.surface }, textColor: colors.ink3, fontSize: 11 },
      grid: { vertLines: { color: colors.line }, horzLines: { color: colors.line } },
      rightPriceScale: { borderColor: colors.line },
      timeScale: { borderColor: colors.line },
    })
    a.candles.applyOptions({ upColor: colors.gain, downColor: colors.loss, wickUpColor: colors.gain, wickDownColor: colors.loss })
    a.vwap.applyOptions({ color: colors.accent })
  }, [colors])

  // Bars. A reload keeps the view; a new symbol or interval refits it.
  useEffect(() => {
    const a = api.current
    if (!a) return
    const lastClose = series.candles.at(-1)?.close ?? 1
    a.candles.applyOptions({ priceFormat: { type: 'price', precision: lastClose < 1 ? 4 : 2, minMove: lastClose < 1 ? 0.0001 : 0.01 } })
    a.candles.setData(series.candles)
    a.volume.setData(series.volume)
    a.vwap.setData(series.vwap)
    a.last = series.candles.at(-1) ?? null
    const view = `${symbol}:${interval.key}`
    if (series.candles.length && a.fitted !== view) {
      a.fitted = view
      const n = series.candles.length
      a.chart.timeScale().setVisibleLogicalRange({ from: Math.max(0, n - 180), to: n + 4 })
    }
  }, [series, symbol, interval.key])

  // The live quote moves the last candle between history reloads.
  const live = quote.data?.last
  useEffect(() => {
    const a = api.current
    if (!a?.last || !live || live <= 0 || quote.data?.symbol !== symbol) return
    let bar = a.last
    if (interval.seconds) {
      const bucket = Math.floor(nyWallSeconds(Date.now()) / interval.seconds) * interval.seconds
      if (bucket > bar.time) bar = { time: bucket, open: live, high: live, low: live, close: live }
    }
    bar = { ...bar, close: live, high: Math.max(bar.high, live), low: Math.min(bar.low, live) }
    a.last = bar
    a.candles.update(bar)
  }, [live, quote.data?.symbol, symbol, interval.seconds])

  // Average cost of the open position.
  const cost = position?.avgCost
  useEffect(() => {
    const a = api.current
    if (!a) return
    if (a.costLine) a.candles.removePriceLine(a.costLine)
    a.costLine = cost
      ? a.candles.createPriceLine({ price: cost, color: colors.warn, lineWidth: 1, lineStyle: LineStyle.Dashed, axisLabelVisible: true, title: 'avg cost' })
      : null
  }, [cost, colors])

  // Legend: the hovered bar, else the latest one carried to the live price.
  const latest = series.candles.at(-1)
  const shown = hover ?? (latest && live > 0 ? { ...latest, close: live, high: Math.max(latest.high, live), low: Math.min(latest.low, live) } : latest)
  const up = shown && shown.close >= shown.open
  return (
    <div className="absolute inset-0">
      <div ref={box} className="absolute inset-0" />
      {shown && (
        <div className="num pointer-events-none absolute left-2 top-1.5 z-10 flex flex-wrap gap-x-3 text-[11px] text-ink-3">
          {['open', 'high', 'low', 'close'].map((k) => (
            <span key={k}>
              {k[0].toUpperCase()} <span className={up ? 'text-gain' : 'text-loss'}>{fmtPrice(shown[k])}</span>
            </span>
          ))}
          {hover?.volume != null && (
            <span>
              Vol <span className="text-ink-2">{compact(hover.volume)}</span>
            </span>
          )}
          {hover?.vwap != null && (
            <span>
              VWAP <span className="text-accent">{fmtPrice(hover.vwap)}</span>
            </span>
          )}
        </div>
      )}
      {history.isLoading && <div className="absolute inset-0 grid place-items-center text-sm text-ink-3">Loading bars…</div>}
      {history.error && !history.data && (
        <div className="absolute inset-0 grid place-items-center px-6 text-center text-sm text-ink-3">No bars: {history.error.message}</div>
      )}
    </div>
  )
}
