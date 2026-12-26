import { useState } from 'react'
import clsx from 'clsx'
import { BrainCircuit } from 'lucide-react'
import { useAgentDecisions } from '../lib/hooks'
import { money, pct, price } from '../lib/format'
import { Badge, Card, Empty, Segmented, StaleNote } from './ui'

const SAID = {
  waiting: ['Waiting', 'neutral'],
  routine: ['Routine', 'neutral'],
  passed: ['Passed', 'neutral'],
  opened: ['Opened', 'accent'],
  called: ['Takes a side', 'accent'],
  kept: ['Kept', 'neutral'],
  tightened: ['Stop closer', 'warn'],
  closed: ['Closed', 'warn'],
}
const SHOW = {
  studied: (r) => r.said !== 'routine',
  trades: (r) => r.result?.shares || r.said === 'opened' || r.kind === 'review',
  all: () => true,
}

/** What an order became, or why the account refused it. */
function Order({ row: { result, refused } }) {
  return (
    <>
      {result?.shares && (
        <p className="num text-[11px] text-ink-2">
          {Math.abs(result.shares)} {result.shares > 0 ? 'bought' : 'sold short'} @ {price(result.average_price)}, stop {price(result.stop)}, until{' '}
          {result.close_by}
        </p>
      )}
      {result?.closed_shares && (
        <p className="num text-[11px] text-ink-2">
          {result.closed_shares} closed @ {price(result.average_price)}
        </p>
      )}
      {refused.map((why) => (
        <p key={why} className="text-[11px] text-warn">
          Refused: {why}
        </p>
      ))}
    </>
  )
}

/** The forecast, and once its last day is over what the stock did next to the market. */
function Forecast({ row: { direction, chance, days, ended } }) {
  if (!chance) return null
  const way = (ended?.stock - ended?.market) * (direction === 'up' ? 1 : -1)
  return (
    <p className="num text-[11px] whitespace-nowrap text-ink-3">
      {chance > 0.5 ? `${direction} ${pct(chance, { digits: 0 })}` : 'no view'} · {days === 0 ? 'to the next close' : `${days} ${days === 1 ? 'day' : 'days'}`}
      {ended && (
        <span
          className={clsx('block', chance > 0.5 && (way > 0 ? 'text-gain' : 'text-loss'))}
          title={`the stock ${pct(ended.stock, { sign: true })}, SPY ${pct(ended.market, { sign: true })}`}
        >
          {pct(ended.stock - ended.market, { sign: true })} next to SPY
        </span>
      )}
    </p>
  )
}

function Row({ row, onSelectSymbol }) {
  const [open, setOpen] = useState(false)
  const [label, tone] = SAID[row.said] ?? ['No decision', 'loss']
  return (
    <li className="grid grid-cols-[auto_auto_1fr_auto] items-start gap-x-3 gap-y-1 border-t border-line px-3 py-2 text-sm first:border-t-0 sm:grid-cols-[2.75rem_3.5rem_8.5rem_1fr_3rem]">
      <span className="num text-ink-3">{row.time.slice(11, 16)}</span>
      <button type="button" className="text-left font-semibold text-accent hover:underline" onClick={() => onSelectSymbol(row.symbol)}>
        {row.symbol}
      </button>
      <div>
        <Badge tone={tone}>{label}</Badge>
        <Forecast row={row} />
      </div>
      <div className="order-last col-span-full min-w-0 sm:order-none sm:col-span-1">
        <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className="text-left">
          <span className="text-xs text-ink-3">{row.title ?? 'The daily look at the position'}</span>
          <span className={clsx('text-[13px] text-ink-2', open ? 'block' : 'line-clamp-2')}>{row.reason}</span>
          {open && row.first_look && <span className="mt-1 block text-xs text-ink-3">First look: {row.first_look}</span>}
        </button>
        <Order row={row} />
      </div>
      <span className="num text-right text-ink-3">{(row.cost_usd * 100).toFixed(1)}¢</span>
    </li>
  )
}

/** What the trading agent read, decided and why, day by day. Hidden until there is something. */
export default function AgentCard({ onSelectSymbol }) {
  const [day, setDay] = useState(null)
  const [show, setShow] = useState('studied')
  const query = useAgentDecisions(day)
  const data = query.data
  if (!query.isError && !data?.day) return null
  const rows = (data?.rows ?? []).filter(SHOW[show])
  const count = (said) => data.rows.filter((r) => r.said === said).length

  return (
    <Card
      title="Agent decisions"
      icon={BrainCircuit}
      actions={
        data && (
          <label className="flex items-center gap-2 text-[11px] text-ink-3">
            Day
            <select
              value={data.day}
              onChange={(e) => setDay(e.target.value === data.days.at(-1) ? null : e.target.value)}
              className="num rounded-md border border-line bg-surface-2 px-2 py-1 text-[12px] text-ink"
            >
              {[...data.days].reverse().map((d) => (
                <option key={d}>{d}</option>
              ))}
            </select>
          </label>
        )
      }
    >
      {!data ? (
        <Empty icon={BrainCircuit} title="Agent decisions unavailable">
          {query.error.message}
        </Empty>
      ) : (
        <>
          <StaleNote query={query} what="agent's decisions" />
          <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 border-b border-line px-3 py-2 text-[13px] text-ink-2">
            <p>
              Filings looked at: {data.looked_at}, of stocks it may trade: {data.tradable}. Routine {count('routine')}, passed {count('passed')}, opened{' '}
              {data.rows.filter((r) => r.result?.shares).length}. Claude cost {money(data.cost_usd)}.
            </p>
            <Segmented
              value={show}
              onChange={setShow}
              options={[
                { value: 'studied', label: 'Studied' },
                { value: 'trades', label: 'Trades' },
                { value: 'all', label: 'All' },
              ]}
            />
          </div>
          {rows.length ? (
            <ul className="max-h-[420px] overflow-y-auto">
              {rows.map((r) => (
                <Row key={r.id} row={r} onSelectSymbol={onSelectSymbol} />
              ))}
            </ul>
          ) : (
            <Empty icon={BrainCircuit} title={show === 'trades' ? 'No trades that day' : 'Nothing studied that day'} />
          )}
        </>
      )}
    </Card>
  )
}
