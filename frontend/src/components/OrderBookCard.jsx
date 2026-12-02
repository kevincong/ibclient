import { useEffect, useRef, useState } from 'react'
import clsx from 'clsx'
import { BookOpen, ChevronDown, ChevronRight } from 'lucide-react'
import { useDepthActive, useDepthPeek } from '../lib/hooks'
import { compact, price } from '../lib/format'
import { Badge, Card, Empty, Spinner } from './ui'

// top trade rate enters when the mean of its last 5 one-second reads leans this far and the
// latest still leans at least LAST_MIN (TTR_ENTER_IMBALANCE / TTR_ENTER_LAST_MIN)
const ENTER = 0.6
const LAST_MIN = 0.45
const READS = 5

/** "algo:top_trade_rate" -> the algo's title (from /algos/); "untagged" -> a client without a tag. */
function readerName(tag, titles) {
  if (tag === 'untagged') return 'untagged client'
  const key = tag.startsWith('algo:') ? tag.slice(5) : tag
  return titles[key] ?? key
}

function Gauge({ value, mean }) {
  const pos = (v) => `${((v + 1) / 2) * 100}%`
  return (
    <div className="flex flex-col gap-1.5">
      <div className="relative h-3 rounded-full bg-surface-3">
        {[-ENTER, -LAST_MIN, LAST_MIN, ENTER].map((t) => (
          <span key={t} className={clsx('absolute top-0 h-3 w-px', Math.abs(t) === ENTER ? 'bg-ink-2' : 'bg-ink-3')} style={{ left: pos(t) }} />
        ))}
        <span className="absolute top-0 h-3 w-px bg-line" style={{ left: '50%' }} />
        {value != null && (
          <span
            className={clsx('absolute -top-0.5 h-4 w-1.5 -translate-x-1/2 rounded-sm', value >= 0 ? 'bg-long' : 'bg-short')}
            style={{ left: pos(value) }}
            title={`latest read ${value.toFixed(2)}`}
          />
        )}
        {mean != null && (
          <span className="absolute top-0.5 h-2 w-2 -translate-x-1/2 rounded-full border-2 border-ink bg-surface" style={{ left: pos(mean) }} title={`${READS}-read mean ${mean.toFixed(2)}`} />
        )}
      </div>
      <div className="flex justify-between text-[11px] text-ink-3">
        <span>asks heavier</span>
        <span>bids heavier</span>
      </div>
    </div>
  )
}

function Ladder({ book }) {
  const asks = [...book.asks].sort((a, b) => b.price - a.price) // best ask at the bottom
  const bids = [...book.bids].sort((a, b) => b.price - a.price)
  const most = Math.max(1, ...book.asks.map((r) => r.size), ...book.bids.map((r) => r.size))
  const mid = book.bids.length && book.asks.length ? (bids[0].price + asks[asks.length - 1].price) / 2 : null
  const row = (r, side, i) => (
    <tr key={`${side}${i}`} className="relative">
      <td className="px-2 py-0.5 text-ink-3">{r.exchange || '—'}</td>
      <td className={clsx('num px-2 py-0.5 text-right', side === 'ask' ? 'text-short' : 'text-long')}>{price(r.price)}</td>
      <td className="num relative px-2 py-0.5 text-right">
        <span
          className={clsx('absolute inset-y-0.5 right-0 rounded-sm', side === 'ask' ? 'bg-short/15' : 'bg-long/15')}
          style={{ width: `${(r.size / most) * 100}%` }}
        />
        <span className="relative">{compact(r.size)}</span>
      </td>
    </tr>
  )
  return (
    <table className="w-full text-xs">
      <thead className="text-left text-[11px] text-ink-3">
        <tr>
          <th className="px-2 py-1 font-medium">Exchange</th>
          <th className="px-2 py-1 text-right font-medium">Price</th>
          <th className="px-2 py-1 text-right font-medium">Size</th>
        </tr>
      </thead>
      <tbody>
        {asks.map((r, i) => row(r, 'ask', i))}
        <tr className="border-y border-line bg-surface-2 text-[11px] text-ink-2">
          <td className="px-2 py-1">spread {book.spread != null ? price(book.spread) : '—'}</td>
          <td className="num px-2 py-1 text-right">mid {price(mid)}</td>
          <td className="num px-2 py-1 text-right" title="size-weighted mid at the touch (Stoikov)">micro {price(book.microprice)}</td>
        </tr>
        {bids.map((r, i) => row(r, 'bid', i))}
      </tbody>
    </table>
  )
}

/** Level 2 for the books the backend already streams. IBKR allows 3 books at once and the
 * algos / Book Recorder hold them, so this never asks for one: it shows what they read. */
export default function OrderBookCard({ selected, algos, onSelectSymbol }) {
  const [open, setOpen] = useState(true)
  const [tab, setTab] = useState(null)
  const active = useDepthActive(open)
  const books = active.data ?? []
  const symbols = books.map((b) => b.symbol)
  const shown = symbols.includes(tab) ? tab : symbols.includes(selected) ? selected : symbols[0]
  const book = useDepthPeek(shown, open && !!shown)
  const titles = Object.fromEntries((algos ?? []).map((a) => [a.key, a.title]))

  // the dashboard's own 1-s reads of the shown book, for a mean like the algo's
  const reads = useRef({ symbol: null, values: [] })
  const [mean, setMean] = useState(null)
  useEffect(() => {
    const v = book.data?.imbalance
    if (shown !== reads.current.symbol) reads.current = { symbol: shown, values: [] }
    if (v == null || book.data?.symbol !== shown) return
    const values = [...reads.current.values, v].slice(-READS)
    reads.current.values = values
    setMean(values.length === READS ? values.reduce((a, b) => a + b, 0) / READS : null)
  }, [book.dataUpdatedAt, shown]) // eslint-disable-line react-hooks/exhaustive-deps

  const info = books.find((b) => b.symbol === shown)
  return (
    <Card
      title="Order book"
      icon={BookOpen}
      actions={
        <button type="button" className="flex items-center gap-1 text-xs text-ink-3 hover:text-ink" onClick={() => setOpen((o) => !o)}>
          {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          {open ? 'Hide' : 'Show'}
        </button>
      }
    >
      {open && (
        <div className="flex flex-col gap-3 p-4">
          <div className="flex flex-wrap items-center gap-2">
            {symbols.map((s) => (
              <button
                key={s}
                type="button"
                onClick={() => {
                  setTab(s)
                  onSelectSymbol?.(s) // the chart, ticket and options panel follow the book
                }}
                className={clsx('rounded-md border px-2 py-1 text-xs', s === shown ? 'border-accent text-accent' : 'border-line text-ink-2 hover:bg-surface-2')}
              >
                {s}
                {s === selected && <span className="ml-1 text-ink-3">(selected)</span>}
              </button>
            ))}
            <span className="ml-auto text-[11px] text-ink-3">{books.length} of 3 depth lines streaming · read-only, never takes a line</span>
          </div>
          {active.isLoading ? (
            <Spinner label="Loading books" />
          ) : active.isError ? (
            <Empty title="Order books unavailable">{active.error.message}</Empty>
          ) : !shown ? (
            <Empty title="No book streaming">
              The dashboard shows only the books an algo or the Book Recorder is reading (IBKR allows 3 at once). They
              stream during the regular session.
            </Empty>
          ) : (
            <div className="grid gap-4 md:grid-cols-[minmax(0,360px)_minmax(0,1fr)]">
              <div>
                {book.data && book.data.symbol === shown ? (
                  <Ladder book={book.data} />
                ) : book.isError ? (
                  <Empty title={`${shown}: book gone`}>{book.error.message}</Empty>
                ) : (
                  <Spinner label={`Loading ${shown}`} />
                )}
              </div>
              <div className="flex flex-col gap-3 text-xs">
                <div className="flex items-center gap-2">
                  <button type="button" className="text-sm font-semibold text-ink hover:text-accent" onClick={() => onSelectSymbol?.(shown)}>
                    {shown}
                  </button>
                  <Badge tone="neutral">{info?.smart_depth ? 'SMART depth' : 'one exchange'}</Badge>
                  <span className="text-ink-3">streaming {info ? Math.round(info.age_s) : '—'} s</span>
                </div>
                <div>
                  <div className="mb-1 flex justify-between text-ink-2">
                    <span>Imbalance (5 prices a side, level i × 0.6^i)</span>
                    <span className="num">
                      {book.data?.imbalance != null ? book.data.imbalance.toFixed(2) : '—'}
                      {mean != null && <span className="text-ink-3"> · {READS}-read mean {mean.toFixed(2)}</span>}
                    </span>
                  </div>
                  <Gauge value={book.data?.symbol === shown ? book.data?.imbalance : null} mean={mean} />
                  <p className="mt-1 text-[11px] text-ink-3">
                    Ticks: top trade rate enters when its {READS}-read mean passes ±{ENTER} with the latest past ±{LAST_MIN}.
                    The mean here is the dashboard's own 1-s reads, close to but not the algo's.
                  </p>
                </div>
                <div>
                  <div className="mb-1 text-ink-2">Read by</div>
                  <ul className="flex flex-col gap-0.5">
                    {Object.entries(info?.readers ?? {}).map(([tag, age]) => (
                      <li key={tag} className="flex justify-between">
                        <span>{readerName(tag, titles)}</span>
                        <span className={clsx('num', age > 3 ? 'text-warn' : 'text-ink-3')}>{age.toFixed(1)} s ago</span>
                      </li>
                    ))}
                    {!Object.keys(info?.readers ?? {}).length && <li className="text-ink-3">no reads yet</li>}
                  </ul>
                  <p className="mt-1 text-[11px] text-ink-3">Unread for 3 s, a book can be given up for another symbol.</p>
                </div>
              </div>
            </div>
          )}
        </div>
      )}
    </Card>
  )
}
