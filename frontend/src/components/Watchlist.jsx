import { useState } from 'react'
import clsx from 'clsx'
import { Bot, Radar, Search } from 'lucide-react'
import { money, tone } from '../lib/format'
import { SCANS } from '../lib/scans'
import { Card, Spinner, inputClass } from './ui'

function Row({ symbol, active, onSelect, rank, pos, algo }) {
  return (
    <button
      onClick={() => onSelect(symbol)}
      className={clsx(
        'group flex w-full items-center gap-2 border-l-2 px-3 py-2 text-left transition',
        active ? 'border-accent bg-accent/10' : 'border-transparent hover:bg-surface-2',
      )}
    >
      <span className="num w-5 text-right text-[11px] text-ink-3">{rank ?? ''}</span>
      <span className="flex-1 truncate text-sm font-semibold">{symbol}</span>
      {algo && <Bot size={13} className={algo.running ? 'text-accent' : 'text-ink-3'} aria-label={algo.title} />}
      {pos ? (
        <span className="flex flex-col items-end leading-tight">
          <span className={clsx('num text-xs font-medium', pos.position > 0 ? 'text-long' : 'text-short')}>
            {pos.position > 0 ? '+' : ''}
            {pos.position}
          </span>
          <span className={clsx('num text-[11px]', tone(pos.unrealizedPNL))}>{money(pos.unrealizedPNL, { sign: true })}</span>
        </span>
      ) : null}
    </button>
  )
}

export default function Watchlist({ scanner, scan, onScan, held, selected, onSelect, attribution }) {
  const [query, setQuery] = useState('')
  const { data, isLoading, isError, error } = scanner
  const scanned = data?.symbols ?? []
  const heldBySymbol = Object.fromEntries(held.map((p) => [p.symbol, p]))
  const scanOnly = scanned.filter((s) => !heldBySymbol[s])

  const submit = (e) => {
    e.preventDefault()
    const s = query.trim().toUpperCase()
    if (s) onSelect(s)
    setQuery('')
  }

  return (
    <Card title="Watchlist" icon={Radar} className="h-full" bodyClassName="flex flex-col">
      <form onSubmit={submit} className="relative border-b border-line p-2.5">
        <Search size={14} className="absolute top-1/2 left-5 -translate-y-1/2 text-ink-3" />
        <input
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Look up symbol…"
          className={clsx(inputClass, 'pl-8 font-sans uppercase placeholder:normal-case')}
          aria-label="Look up symbol"
        />
      </form>
      <div className="min-h-0 flex-1 overflow-y-auto pb-2">
        {held.length > 0 && (
          <>
            <div className="px-3 pt-3 pb-1 text-[11px] font-medium tracking-wide text-ink-3 uppercase">Holdings</div>
            {held.map((p) => (
              <Row
                key={p.symbol}
                symbol={p.symbol}
                pos={p}
                rank={scanned.includes(p.symbol) ? scanned.indexOf(p.symbol) + 1 : null}
                active={p.symbol === selected}
                onSelect={onSelect}
                algo={attribution[p.symbol]}
              />
            ))}
          </>
        )}
        <div className="flex items-center gap-2 px-3 pt-3 pb-1">
          <label htmlFor="watchlist-scan" className="text-[11px] font-medium tracking-wide text-ink-3 uppercase">
            Scan
          </label>
          <select
            id="watchlist-scan"
            value={scan.key}
            onChange={(e) => onScan(e.target.value)}
            title={scan.note}
            className="min-w-0 flex-1 rounded border border-line bg-surface-2 px-1.5 py-0.5 text-xs text-ink"
          >
            {SCANS.map((s) => (
              <option key={s.key} value={s.key}>
                {s.label}
              </option>
            ))}
          </select>
        </div>
        <p className="px-3 pb-1 text-[11px] text-ink-3">{scan.note}</p>
        {isLoading ? (
          <Spinner label="Scanning…" />
        ) : isError ? (
          <p className="px-3 py-2 text-xs text-loss">{error.message}</p>
        ) : scanOnly.length === 0 ? (
          <p className="px-3 py-2 text-xs text-ink-3">No names right now (market closed?).</p>
        ) : (
          scanOnly.map((s) => (
            <Row
              key={s}
              symbol={s}
              rank={scanned.indexOf(s) + 1}
              active={s === selected}
              onSelect={onSelect}
              algo={attribution[s]}
            />
          ))
        )}
      </div>
    </Card>
  )
}
