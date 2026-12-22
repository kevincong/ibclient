import { useRef, useState } from 'react'
import clsx from 'clsx'
import { Scale } from 'lucide-react'
import { money, pct, tone } from '../lib/format'
import { Card, Empty, Unread } from './ui'

function Legend() {
  return (
    <div className="flex items-center gap-3 text-[11px] text-ink-2">
      <span className="flex items-center gap-1.5">
        <span className="h-2 w-3 rounded-sm bg-short" /> Short
      </span>
      <span className="flex items-center gap-1.5">
        <span className="h-2 w-3 rounded-sm bg-long" /> Long
      </span>
    </div>
  )
}

/**
 * Net exposure by position: a diverging bar per symbol from a shared zero
 * baseline (shorts left, longs right), sized by market value. Direction and
 * the legend both carry long/short, so identity never rests on color alone.
 */
export default function ExposureChart({ query, rows, netLiq }) {
  const ref = useRef(null)
  const [hover, setHover] = useState(null)
  const sorted = [...rows].sort((a, b) => Math.abs(b.marketValue) - Math.abs(a.marketValue))
  const max = Math.max(1, ...sorted.map((r) => Math.abs(r.marketValue || 0)))
  const long = rows.filter((r) => r.marketValue > 0).reduce((a, r) => a + r.marketValue, 0)
  const short = rows.filter((r) => r.marketValue < 0).reduce((a, r) => a - r.marketValue, 0)
  const net = long - short

  const move = (e, r) => {
    const box = ref.current.getBoundingClientRect()
    setHover({ r, x: e.clientX - box.left, y: e.clientY - box.top, w: box.width })
  }

  return (
    <Card title="Exposure" icon={Scale} actions={rows.length ? <Legend /> : null}>
      {!query.data ? (
        <Unread query={query} icon={Scale} what="positions" />
      ) : rows.length === 0 ? (
        <Empty icon={Scale} title="Flat">
          No market exposure.
        </Empty>
      ) : (
        <div className="p-4">
          <dl className="num mb-4 grid grid-cols-3 gap-2 text-sm">
            {[
              ['Long', long],
              ['Short', short],
              ['Net', net],
            ].map(([k, v]) => (
              <div key={k}>
                <dt className="font-sans text-[11px] text-ink-3 uppercase">{k}</dt>
                <dd className="font-semibold">{money(v, { compact: true })}</dd>
                <dd className="text-[11px] text-ink-3">{netLiq ? pct(v / netLiq, { digits: 1 }) + ' NLV' : ' '}</dd>
              </div>
            ))}
          </dl>

          <div ref={ref} className="relative" onMouseLeave={() => setHover(null)} role="list" aria-label="Exposure by symbol">
            {sorted.map((r) => {
              const w = (Math.abs(r.marketValue || 0) / max) * 100
              const isLong = r.marketValue >= 0
              const label = netLiq ? pct(Math.abs(r.marketValue) / netLiq, { digits: 1 }) : money(r.marketValue, { compact: true })
              return (
                <div
                  key={r.symbol}
                  role="listitem"
                  aria-label={`${r.symbol} ${isLong ? 'long' : 'short'} ${money(Math.abs(r.marketValue))}`}
                  onMouseMove={(e) => move(e, r)}
                  className={clsx('grid grid-cols-[52px_1fr_1fr] items-center rounded py-1', hover?.r === r && 'bg-surface-2')}
                >
                  <span className="truncate text-xs font-semibold">{r.symbol}</span>
                  {/* short half grows leftward from the baseline */}
                  <div className="flex h-3 items-center justify-end gap-1.5 border-r border-ink-3/60">
                    {!isLong && (
                      <>
                        <span className="num text-[11px] text-ink-2">{label}</span>
                        <div className="h-2.5 rounded-l-[4px] bg-short" style={{ width: `calc(${w}% - 40px)`, minWidth: 2 }} />
                      </>
                    )}
                  </div>
                  <div className="flex h-3 items-center gap-1.5">
                    {isLong && (
                      <>
                        <div className="h-2.5 rounded-r-[4px] bg-long" style={{ width: `calc(${w}% - 40px)`, minWidth: 2 }} />
                        <span className="num text-[11px] text-ink-2">{label}</span>
                      </>
                    )}
                  </div>
                </div>
              )
            })}
            {hover && (
              <div
                className="pointer-events-none absolute z-10 w-44 rounded-lg border border-line bg-surface px-3 py-2 text-xs shadow-xl"
                style={{ left: Math.max(0, Math.min(hover.x + 12, hover.w - 180)), top: hover.y + 12 }}
              >
                <div className="mb-1 font-semibold">
                  {hover.r.symbol} <span className="font-normal text-ink-3">{hover.r.marketValue >= 0 ? 'long' : 'short'}</span>
                </div>
                <div className="num flex justify-between text-ink-2">
                  <span>Value</span>
                  <span className="text-ink">{money(Math.abs(hover.r.marketValue))}</span>
                </div>
                {netLiq ? (
                  <div className="num flex justify-between text-ink-2">
                    <span>Weight</span>
                    <span className="text-ink">{pct(Math.abs(hover.r.marketValue) / netLiq, { digits: 1 })}</span>
                  </div>
                ) : null}
                <div className="num flex justify-between text-ink-2">
                  <span>Unrealized</span>
                  <span className={tone(hover.r.unrealizedPNL)}>{money(hover.r.unrealizedPNL, { sign: true })}</span>
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </Card>
  )
}
