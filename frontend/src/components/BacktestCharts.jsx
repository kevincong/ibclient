import { useId, useMemo, useState } from 'react'
import clsx from 'clsx'
import { dayOf, shortDay, ticks, timeET, useWidth } from '../lib/chart'
import { useBacktestBars } from '../lib/hooks'
import { money, price, tone } from '../lib/format'
import { Empty, Spinner } from './ui'

const H = 220
const PAD = { top: 16, right: 14, bottom: 24, left: 58 }
const axisMoney = (v) => money(v, { compact: true, sign: true }).replace('.00', '')
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v))

/** Indices of at most `max` evenly spread labels out of `n`. */
function spread(n, max) {
  const step = Math.max(1, Math.ceil(n / max))
  const out = []
  for (let i = 0; i < n; i += step) out.push(i)
  return out
}

function Tip({ x, width, w = 176, children }) {
  return (
    <div
      className="pointer-events-none absolute z-10 rounded-lg border border-line bg-surface px-3 py-2 text-xs shadow-xl"
      style={{ width: w, left: clamp(x + 12, 0, width - w - 4), top: PAD.top }}
    >
      {children}
    </div>
  )
}

const TipRow = ({ k, children, className }) => (
  <div className="num flex justify-between gap-3 text-ink-3">
    <span className="font-sans">{k}</span>
    <span className={className ?? 'text-ink-2'}>{children}</span>
  </div>
)

/**
 * Cumulative net P&L trade by trade (x = trade number, so nights and
 * weekends take no room), washed green above zero and red below. Hover or
 * arrow keys read a trade; click or Enter selects it. `trades` are closed
 * round trips in exit order.
 */
export function EquityChart({ trades, selected, onSelect }) {
  const [wrap, width] = useWidth()
  const [hover, setHover] = useState(null)
  const id = `eq-${useId().replace(/[^a-zA-Z0-9]/g, '')}`

  const g = useMemo(() => {
    const pts = []
    for (const [i, t] of trades.entries()) {
      const eq = (pts[i - 1]?.eq ?? 0) + t.pnl
      const peak = Math.max(pts[i - 1]?.peak ?? 0, eq)
      pts.push({ i: i + 1, eq, peak, dd: peak - eq, t, day: dayOf(t.exit_time) })
    }
    const n = pts.length
    const ys = pts.map((p) => p.eq)
    const yLo = Math.min(0, ...ys)
    const yHi = Math.max(0, ...ys)
    const pad = (yHi - yLo || 1) * 0.08
    const iw = width - PAD.left - PAD.right
    const ih = H - PAD.top - PAD.bottom
    const sx = (i) => PAD.left + (i / n) * iw
    const sy = (y) => PAD.top + (1 - (y - (yLo - pad)) / (yHi - yLo + 2 * pad)) * ih
    const line = `M${sx(0).toFixed(1)},${sy(0).toFixed(1)}` + pts.map((p) => `L${sx(p.i).toFixed(1)},${sy(p.eq).toFixed(1)}`).join('')
    const area = `${line}L${sx(n).toFixed(1)},${sy(0).toFixed(1)}Z`
    const dayStarts = pts.filter((p, k) => k === 0 || pts[k - 1].day !== p.day)
    const xLabels =
      dayStarts.length > 1
        ? spread(dayStarts.length, Math.floor(iw / 64)).map((k) => ({ x: sx(dayStarts[k].i - 1), text: shortDay(dayStarts[k].day) }))
        : ticks(0, n, 5)
            .filter((v) => Number.isInteger(v) && v > 0)
            .map((v) => ({ x: sx(v), text: `#${v}` }))
    return { pts, n, iw, ih, sx, sy, line, area, xLabels, yTicks: ticks(yLo - pad, yHi + pad, 4) }
  }, [trades, width])

  const at = (px) => clamp(Math.round(((px - PAD.left) / g.iw) * g.n), 1, g.n) - 1
  const onKey = (e) => {
    if (e.key === 'Enter' && hover != null) return onSelect(g.pts[hover].t)
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
    e.preventDefault()
    setHover(clamp((hover ?? g.n - 1) + (e.key === 'ArrowRight' ? 1 : -1), 0, g.n - 1))
  }
  const zeroY = g.sy(0)
  const p = hover != null ? g.pts[hover] : null
  const sel = selected ? g.pts.find((q) => q.t === selected) : null

  return (
    <div
      ref={wrap}
      className="relative cursor-pointer"
      tabIndex={0}
      role="img"
      aria-label={`Cumulative net profit and loss over ${g.n} trades. ${p ? `After trade ${p.i}: ${money(p.eq, { sign: true })}` : 'Use arrow keys to read values.'}`}
      onMouseMove={(e) => setHover(at(e.clientX - e.currentTarget.getBoundingClientRect().left))}
      onMouseLeave={() => setHover(null)}
      onBlur={() => setHover(null)}
      onKeyDown={onKey}
      onClick={() => p && onSelect(p.t)}
    >
      <svg width={width} height={H} className="block">
        <defs>
          <clipPath id={`${id}-gain`}>
            <rect x={PAD.left} y={PAD.top} width={g.iw} height={Math.max(0, zeroY - PAD.top)} />
          </clipPath>
          <clipPath id={`${id}-loss`}>
            <rect x={PAD.left} y={zeroY} width={g.iw} height={Math.max(0, PAD.top + g.ih - zeroY)} />
          </clipPath>
        </defs>
        {g.yTicks.map((t) => (
          <g key={t}>
            <line x1={PAD.left} x2={PAD.left + g.iw} y1={g.sy(t)} y2={g.sy(t)} stroke="var(--line)" strokeWidth={t === 0 ? 0 : 1} />
            <text x={PAD.left - 8} y={g.sy(t) + 3.5} textAnchor="end" className="num fill-ink-3 text-[10px]">
              {axisMoney(t)}
            </text>
          </g>
        ))}
        {g.xLabels.map((l) => (
          <text key={l.text} x={l.x} y={H - 7} textAnchor="middle" className="num fill-ink-3 text-[10px]">
            {l.text}
          </text>
        ))}
        <path d={g.area} fill="var(--gain)" opacity="0.14" clipPath={`url(#${id}-gain)`} />
        <path d={g.area} fill="var(--loss)" opacity="0.14" clipPath={`url(#${id}-loss)`} />
        <line x1={PAD.left} x2={PAD.left + g.iw} y1={zeroY} y2={zeroY} stroke="var(--ink-3)" strokeWidth="1" />
        <path d={g.line} fill="none" stroke="var(--accent)" strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" />
        {sel && <circle cx={g.sx(sel.i)} cy={g.sy(sel.eq)} r="5" fill="var(--surface)" stroke="var(--ink)" strokeWidth="2" />}
        {p && (
          <g>
            <line x1={g.sx(p.i)} x2={g.sx(p.i)} y1={PAD.top} y2={PAD.top + g.ih} stroke="var(--ink-2)" strokeWidth="1" />
            <circle cx={g.sx(p.i)} cy={g.sy(p.eq)} r="4" fill="var(--accent)" stroke="var(--surface)" strokeWidth="2" />
          </g>
        )}
      </svg>
      {p && (
        <Tip x={g.sx(p.i)} width={width} w={190}>
          <div className={clsx('num text-sm font-semibold', tone(p.eq))}>{money(p.eq, { sign: true })}</div>
          <TipRow k={`#${p.i} ${p.t.symbol} ${p.t.side}`} className={tone(p.t.pnl)}>
            {money(p.t.pnl, { sign: true })}
          </TipRow>
          <TipRow k="Closed">
            {shortDay(p.day)} {timeET(p.t.exit_time)}
          </TipRow>
          <TipRow k="Below peak">{p.dd > 0.005 ? money(p.dd) : '—'}</TipRow>
        </Tip>
      )}
    </div>
  )
}

/** A bar from the zero line to `y`, rounded at the data end only. */
function barPath(x, w, y0, y) {
  const r = Math.min(4, w / 2, Math.abs(y - y0))
  const s = y < y0 ? 1 : -1 // towards the baseline
  return `M${x},${y0}L${x},${y + s * r}Q${x},${y} ${x + r},${y}L${x + w - r},${y}Q${x + w},${y} ${x + w},${y + s * r}L${x + w},${y0}Z`
}

/** Net P&L per trading day: bars up (gain) or down (loss) from zero. `days` = [{ day, pnl, trades }]. */
export function DailyPnlChart({ days }) {
  const [wrap, width] = useWidth(200)
  const [hover, setHover] = useState(null)
  const n = days.length
  const ys = days.map((d) => d.pnl)
  const yLo = Math.min(0, ...ys)
  const yHi = Math.max(0, ...ys)
  const pad = (yHi - yLo || 1) * 0.08
  const iw = width - PAD.left - PAD.right
  const ih = H - PAD.top - PAD.bottom
  const band = iw / n
  const bw = clamp(band - 2, 1, 28)
  const sy = (y) => PAD.top + (1 - (y - (yLo - pad)) / (yHi - yLo + 2 * pad)) * ih
  const cx = (i) => PAD.left + band * (i + 0.5)
  const d = hover != null ? days[hover] : null

  const onKey = (e) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
    e.preventDefault()
    setHover(clamp((hover ?? n - 1) + (e.key === 'ArrowRight' ? 1 : -1), 0, n - 1))
  }

  return (
    <div
      ref={wrap}
      className="relative"
      tabIndex={0}
      role="img"
      aria-label={`Net profit and loss per day over ${n} days. ${d ? `${shortDay(d.day)}: ${money(d.pnl, { sign: true })}` : 'Use arrow keys to read values.'}`}
      onMouseMove={(e) => setHover(clamp(Math.floor((e.clientX - e.currentTarget.getBoundingClientRect().left - PAD.left) / band), 0, n - 1))}
      onMouseLeave={() => setHover(null)}
      onBlur={() => setHover(null)}
      onKeyDown={onKey}
    >
      <svg width={width} height={H} className="block">
        {ticks(yLo - pad, yHi + pad, 4).map((t) => (
          <g key={t}>
            <line x1={PAD.left} x2={PAD.left + iw} y1={sy(t)} y2={sy(t)} stroke="var(--line)" strokeWidth={t === 0 ? 0 : 1} />
            <text x={PAD.left - 8} y={sy(t) + 3.5} textAnchor="end" className="num fill-ink-3 text-[10px]">
              {axisMoney(t)}
            </text>
          </g>
        ))}
        {hover != null && <rect x={PAD.left + band * hover} y={PAD.top} width={band} height={ih} fill="var(--surface-2)" />}
        {days.map((day, i) => (
          <path key={day.day} d={barPath(cx(i) - bw / 2, bw, sy(0), sy(day.pnl))} fill={day.pnl >= 0 ? 'var(--gain)' : 'var(--loss)'} />
        ))}
        <line x1={PAD.left} x2={PAD.left + iw} y1={sy(0)} y2={sy(0)} stroke="var(--ink-3)" strokeWidth="1" />
        {spread(n, Math.max(1, Math.floor(iw / 56))).map((i) => (
          <text key={i} x={cx(i)} y={H - 7} textAnchor="middle" className="num fill-ink-3 text-[10px]">
            {shortDay(days[i].day)}
          </text>
        ))}
      </svg>
      {d && (
        <Tip x={cx(hover)} width={width} w={150}>
          <div className={clsx('num text-sm font-semibold', tone(d.pnl))}>{money(d.pnl, { sign: true })}</div>
          <TipRow k={shortDay(d.day)}>
            {d.trades} trade{d.trades === 1 ? '' : 's'}
          </TipRow>
        </Tip>
      )}
    </div>
  )
}

const MARGIN_MS = 30 * 60000

/**
 * One round trip on the backtest data's real bars: the close line inside its
 * high-low band, the holding period shaded, entry and exit marked at their
 * fill prices. x is the bar number, so a multi-day hold has no overnight gaps.
 */
export function TradeChart({ trade }) {
  const [wrap, width] = useWidth()
  const [hover, setHover] = useState(null)
  const t0 = new Date(trade.entry_time).getTime()
  const closed = !!trade.exit_time
  const t1 = closed ? new Date(trade.exit_time).getTime() : null
  const margin = closed ? Math.max(MARGIN_MS, (t1 - t0) * 0.25) : MARGIN_MS
  const query = useBacktestBars(trade.symbol, t0 - margin, closed ? t1 + margin : t0 + 8 * MARGIN_MS)
  const bars = query.data?.bars

  const g = useMemo(() => {
    if (!bars?.length) return null
    const n = bars.length
    const levels = [trade.entry_price, ...(closed ? [trade.exit_price] : [])]
    const lo = Math.min(...bars.map((b) => b[3]), ...levels)
    const hi = Math.max(...bars.map((b) => b[2]), ...levels)
    const pad = (hi - lo || lo * 0.001) * 0.1
    const iw = width - PAD.left - PAD.right
    const ih = H - PAD.top - PAD.bottom
    const sx = (i) => PAD.left + (n > 1 ? i / (n - 1) : 0.5) * iw
    const sy = (y) => PAD.top + (1 - (y - (lo - pad)) / (hi - lo + 2 * pad)) * ih
    // Fractional bar position of an instant (between the bars around it).
    const pos = (ms) => {
      const s = ms / 1000
      let i = bars.findIndex((b) => b[0] > s)
      if (i === -1) return n - 1
      if (i === 0) return 0
      i -= 1
      return i + clamp((s - bars[i][0]) / (bars[i + 1][0] - bars[i][0]), 0, 1)
    }
    const path = (k) => bars.map((b, i) => `${i ? 'L' : 'M'}${sx(i).toFixed(1)},${sy(b[k]).toFixed(1)}`).join('')
    const band = `${path(2)}${bars.map((b, i) => `L${sx(n - 1 - i).toFixed(1)},${sy(bars[n - 1 - i][3]).toFixed(1)}`).join('')}Z`
    const multiDay = dayOf(bars[0][0] * 1000) !== dayOf(bars[n - 1][0] * 1000)
    const xLabels = spread(n, Math.max(2, Math.floor(iw / 70))).map((i) => ({
      x: sx(i),
      text: multiDay ? shortDay(dayOf(bars[i][0] * 1000)) : timeET(bars[i][0] * 1000),
    }))
    return { n, iw, ih, sx, sy, band, close: path(4), xIn: sx(pos(t0)), xOut: closed ? sx(pos(t1)) : sx(n - 1), xLabels, yTicks: ticks(lo - pad, hi + pad, 4) }
  }, [bars, width, trade, closed, t0, t1])

  if (query.isLoading) return <Spinner label="Loading bars…" />
  if (!g)
    return (
      <Empty title={`No bars for ${trade.symbol}`}>
        {query.error?.message ?? 'The backtest data folder no longer has this symbol for these dates.'}
      </Empty>
    )

  const long = trade.side === 'long'
  const b = hover != null ? bars[hover] : null
  const yIn = g.sy(trade.entry_price)
  const yOut = g.sy(trade.exit_price)
  const anchor = (x) => (x > width - 90 ? 'end' : 'start')
  const onKey = (e) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
    e.preventDefault()
    setHover(clamp((hover ?? 0) + (e.key === 'ArrowRight' ? 1 : -1), 0, g.n - 1))
  }

  return (
    <div
      ref={wrap}
      className="relative"
      tabIndex={0}
      role="img"
      aria-label={`${trade.symbol} price around the ${trade.side} trade: entry ${price(trade.entry_price)}${closed ? `, exit ${price(trade.exit_price)}` : ', still open'}.`}
      onMouseMove={(e) => setHover(clamp(Math.round(((e.clientX - e.currentTarget.getBoundingClientRect().left - PAD.left) / g.iw) * (g.n - 1)), 0, g.n - 1))}
      onMouseLeave={() => setHover(null)}
      onBlur={() => setHover(null)}
      onKeyDown={onKey}
    >
      <svg width={width} height={H} className="block">
        {g.yTicks.map((t) => (
          <g key={t}>
            <line x1={PAD.left} x2={PAD.left + g.iw} y1={g.sy(t)} y2={g.sy(t)} stroke="var(--line)" strokeWidth="1" />
            <text x={PAD.left - 8} y={g.sy(t) + 3.5} textAnchor="end" className="num fill-ink-3 text-[10px]">
              {price(t)}
            </text>
          </g>
        ))}
        {g.xLabels.map((l) => (
          <text key={l.x} x={l.x} y={H - 7} textAnchor="middle" className="num fill-ink-3 text-[10px]">
            {l.text}
          </text>
        ))}
        {/* holding period, tinted by the outcome */}
        <rect
          x={g.xIn}
          y={PAD.top}
          width={Math.max(1, g.xOut - g.xIn)}
          height={g.ih}
          fill={trade.pnl >= 0 ? 'var(--gain)' : 'var(--loss)'}
          opacity="0.08"
        />
        <path d={g.band} fill="var(--ink-3)" opacity="0.18" />
        <path d={g.close} fill="none" stroke="var(--accent)" strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" />

        <line x1={g.xIn} x2={g.xOut} y1={yIn} y2={yIn} stroke="var(--ink-2)" strokeWidth="1" strokeDasharray="4 3" />
        <line x1={g.xIn} x2={g.xIn} y1={PAD.top} y2={PAD.top + g.ih} stroke="var(--ink-3)" strokeWidth="1" />
        <circle cx={g.xIn} cy={yIn} r="5" fill="var(--ink)" stroke="var(--surface)" strokeWidth="2" />
        <text x={g.xIn + (anchor(g.xIn) === 'end' ? -8 : 8)} y={11} textAnchor={anchor(g.xIn)} className="fill-ink-2 text-[10px] font-medium">
          {long ? 'Buy' : 'Short'} {price(trade.entry_price)}
        </text>
        {closed && (
          <g>
            <line x1={g.xOut} x2={g.xOut} y1={PAD.top} y2={PAD.top + g.ih} stroke="var(--ink-3)" strokeWidth="1" />
            <circle cx={g.xOut} cy={yOut} r="5" fill="var(--surface)" stroke="var(--ink)" strokeWidth="2" />
            <text
              x={g.xOut + (anchor(g.xOut) === 'end' ? -8 : 8)}
              y={g.xOut - g.xIn < 110 ? 23 : 11}
              textAnchor={anchor(g.xOut)}
              className="fill-ink-2 text-[10px] font-medium"
            >
              {long ? 'Sell' : 'Cover'} {price(trade.exit_price)}
            </text>
          </g>
        )}
        {b && (
          <g>
            <line x1={g.sx(hover)} x2={g.sx(hover)} y1={PAD.top} y2={PAD.top + g.ih} stroke="var(--ink-2)" strokeWidth="1" />
            <circle cx={g.sx(hover)} cy={g.sy(b[4])} r="4" fill="var(--accent)" stroke="var(--surface)" strokeWidth="2" />
          </g>
        )}
      </svg>
      {b && (
        <Tip x={g.sx(hover)} width={width} w={150}>
          <div className="num text-sm font-semibold text-ink">{price(b[4])}</div>
          <TipRow k={shortDay(dayOf(b[0] * 1000))}>{timeET(b[0] * 1000)}</TipRow>
          <TipRow k="High">{price(b[2])}</TipRow>
          <TipRow k="Low">{price(b[3])}</TipRow>
          <TipRow k="Volume">{Math.round(b[5]).toLocaleString()}</TipRow>
        </Tip>
      )}
      <p className="mt-1 flex flex-wrap items-center gap-x-3 px-1 text-[11px] text-ink-3">
        <span className="flex items-center gap-1.5">
          <span className="h-0.5 w-3 rounded bg-accent" /> close
        </span>
        <span className="flex items-center gap-1.5">
          <span className="h-2 w-3 rounded-sm bg-ink-3/30" /> high–low
        </span>
        <span>● entry ○ exit</span>
        <span className="ml-auto">
          real {query.data.minutes}-min bars; fills are simulated inside them
        </span>
      </p>
    </div>
  )
}
