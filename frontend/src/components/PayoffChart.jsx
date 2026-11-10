import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { money, price } from '../lib/format'

const H = 210
const PAD = { top: 18, right: 14, bottom: 24, left: 58 }

/** About `n` round tick values covering [lo, hi]. */
function ticks(lo, hi, n) {
  const span = hi - lo || 1
  const raw = span / n
  const mag = 10 ** Math.floor(Math.log10(raw))
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw)
  const out = []
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(Math.round(v * 1e6) / 1e6)
  return out
}

/**
 * Profit / loss at the front expiry against the underlying price: one line,
 * washed green above the zero baseline and red below it, with the current
 * price and the breakevens marked. Hover (or arrow keys when focused) reads
 * the P/L at a price. `curve` is [[price, dollars], ...] for one unit.
 */
export default function PayoffChart({ curve, spot, breakevens = [], quantity = 1 }) {
  const wrap = useRef(null)
  const [width, setWidth] = useState(520)
  const [hover, setHover] = useState(null)

  useEffect(() => {
    const el = wrap.current
    if (!el) return
    const ro = new ResizeObserver(([e]) => setWidth(Math.max(280, e.contentRect.width)))
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  const g = useMemo(() => {
    const pts = curve.map(([x, y]) => [x, y * quantity])
    const xs = pts.map((p) => p[0])
    const ys = pts.map((p) => p[1])
    const x0 = Math.min(...xs)
    const x1 = Math.max(...xs)
    const yLo = Math.min(0, ...ys)
    const yHi = Math.max(0, ...ys)
    const pad = (yHi - yLo || 1) * 0.08
    const y0 = yLo - pad
    const y1 = yHi + pad
    const iw = width - PAD.left - PAD.right
    const ih = H - PAD.top - PAD.bottom
    const sx = (x) => PAD.left + ((x - x0) / (x1 - x0 || 1)) * iw
    const sy = (y) => PAD.top + (1 - (y - y0) / (y1 - y0)) * ih
    const line = pts.map(([x, y], i) => `${i ? 'L' : 'M'}${sx(x).toFixed(1)},${sy(y).toFixed(1)}`).join('')
    const area = `${line}L${sx(x1).toFixed(1)},${sy(0).toFixed(1)}L${sx(x0).toFixed(1)},${sy(0).toFixed(1)}Z`
    return { pts, x0, x1, sx, sy, line, area, iw, ih, yTicks: ticks(y0, y1, 4), xTicks: ticks(x0, x1, 5) }
  }, [curve, quantity, width])

  const nearest = (px) => {
    let best = 0
    for (let i = 1; i < g.pts.length; i++) if (Math.abs(g.sx(g.pts[i][0]) - px) < Math.abs(g.sx(g.pts[best][0]) - px)) best = i
    return best
  }
  const onMove = (e) => {
    const box = wrap.current.getBoundingClientRect()
    setHover(nearest(e.clientX - box.left))
  }
  const onKey = (e) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return
    e.preventDefault()
    const start = hover ?? nearest(g.sx(spot))
    setHover(Math.max(0, Math.min(g.pts.length - 1, start + (e.key === 'ArrowRight' ? 1 : -1))))
  }

  const zeroY = g.sy(0)
  const point = hover != null ? g.pts[hover] : null
  const inRange = (x) => x >= g.x0 && x <= g.x1
  const id = `payoff-${useId().replace(/[^a-zA-Z0-9]/g, '')}`

  return (
    <div
      ref={wrap}
      className="relative"
      tabIndex={0}
      role="img"
      aria-label={`Profit and loss at expiry by underlying price. ${point ? `At ${price(point[0])}: ${money(point[1], { sign: true })}` : 'Use arrow keys to read values.'}`}
      onMouseMove={onMove}
      onMouseLeave={() => setHover(null)}
      onBlur={() => setHover(null)}
      onKeyDown={onKey}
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
              {money(t, { compact: true, sign: true }).replace('.00', '')}
            </text>
          </g>
        ))}
        {g.xTicks.map((t) => (
          <text key={t} x={g.sx(t)} y={H - 7} textAnchor="middle" className="num fill-ink-3 text-[10px]">
            {t}
          </text>
        ))}

        <path d={g.area} fill="var(--gain)" opacity="0.14" clipPath={`url(#${id}-gain)`} />
        <path d={g.area} fill="var(--loss)" opacity="0.14" clipPath={`url(#${id}-loss)`} />
        {/* zero baseline: the breakeven level */}
        <line x1={PAD.left} x2={PAD.left + g.iw} y1={zeroY} y2={zeroY} stroke="var(--ink-3)" strokeWidth="1" />
        <path d={g.line} fill="none" stroke="var(--accent)" strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" />

        {inRange(spot) && (
          <g>
            <line x1={g.sx(spot)} x2={g.sx(spot)} y1={PAD.top} y2={PAD.top + g.ih} stroke="var(--ink-3)" strokeWidth="1" />
            <text
              x={g.sx(spot)}
              y={11}
              textAnchor={g.sx(spot) > width - 70 ? 'end' : g.sx(spot) < PAD.left + 40 ? 'start' : 'middle'}
              className="fill-ink-2 text-[10px] font-medium"
            >
              Now {price(spot)}
            </text>
          </g>
        )}
        {breakevens.filter(inRange).map((b) => (
          <circle key={b} cx={g.sx(b)} cy={zeroY} r="4" fill="var(--surface)" stroke="var(--ink-2)" strokeWidth="2">
            <title>Breakeven {price(b)}</title>
          </circle>
        ))}

        {point && (
          <g>
            <line x1={g.sx(point[0])} x2={g.sx(point[0])} y1={PAD.top} y2={PAD.top + g.ih} stroke="var(--ink-2)" strokeWidth="1" />
            <circle cx={g.sx(point[0])} cy={g.sy(point[1])} r="4" fill="var(--accent)" stroke="var(--surface)" strokeWidth="2" />
          </g>
        )}
      </svg>

      {point && (
        <div
          className="pointer-events-none absolute z-10 w-40 rounded-lg border border-line bg-surface px-3 py-2 text-xs shadow-xl"
          style={{ left: Math.max(0, Math.min(g.sx(point[0]) + 12, width - 168)), top: PAD.top }}
        >
          <div className={`num text-sm font-semibold ${point[1] > 0 ? 'text-gain' : point[1] < 0 ? 'text-loss' : 'text-ink'}`}>
            {money(point[1], { sign: true })}
          </div>
          <div className="num flex justify-between text-ink-3">
            <span className="font-sans">at expiry, price</span>
            <span className="text-ink-2">{price(point[0])}</span>
          </div>
        </div>
      )}
    </div>
  )
}
