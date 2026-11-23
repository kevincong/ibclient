import { useMemo, useState } from 'react'
import clsx from 'clsx'
import { FlaskConical, Play, RotateCcw, Square, Trash2 } from 'lucide-react'
import { dayOf, shortDay, timeET } from '../lib/chart'
import { useBacktest, useBacktestAction } from '../lib/hooks'
import { ago, money, pct, price, qty, tone } from '../lib/format'
import { useToast } from '../lib/toast'
import { DailyPnlChart, EquityChart, TradeChart } from './BacktestCharts'
import { Badge, Button, Card, ConfirmDialog, Empty, Field, Segmented, Spinner, inputClass } from './ui'

const STATUS = {
  running: { tone: 'accent', label: 'Running' },
  done: { tone: 'neutral', label: 'Done' },
  failed: { tone: 'loss', label: 'Failed' },
  stopped: { tone: 'warn', label: 'Stopped' },
}
// Entries of these algos come from the modelled order book (see backtest/README.md).
const BOOK_DRIVEN = new Set(['top_trade_rate', 'order_flow_imbalance'])
// Algos that also trade outside regular hours live (top trade rate when TTR_SESSIONS says so).
const OFF_HOURS = new Set(['soxl_soxs', 'top_trade_rate'])

/** What this run's results can't tell you, given the algo and the bars on disk. */
function limits(algo, data) {
  const out = []
  if (BOOK_DRIVEN.has(algo)) out.push('It enters on the order book, which is modelled: its results depend on sim.edge, so sweep it (include 0).')
  if (OFF_HOURS.has(algo)) {
    out.push(
      data?.extended_hours
        ? 'Extended-hours spreads use the regular-hours model, which no recording has checked yet: trust a loss, not a pass.'
        : 'These bars are regular hours only, so it trades only 9:30–16:00 here (fetch --ext for extended hours).',
    )
    out.push('No backtest covers the overnight session (20:00–04:00): IB serves no overnight bars.')
  }
  out.push('Spreads are modelled from the bars, checked against recorded regular-hours books (a little tight: python -m backtest calibrate).')
  return out
}
/** "Nov 19 2025 – Nov 18 2026", years shown only when the span crosses one. */
const dataSpan = (a, b) =>
  a && b && a.slice(0, 4) !== b.slice(0, 4) ? `${shortDay(a)} ${a.slice(0, 4)} – ${shortDay(b)} ${b.slice(0, 4)}` : `${shortDay(a)} – ${shortDay(b)}`
const sessionsLabel = (data) => (data?.extended_hours ? 'incl. extended hours' : 'regular hours')

const num = (v, digits = 2) => (typeof v === 'number' ? v.toFixed(digits) : '—')
const range = (r) => (r.from ? (r.from === r.to ? shortDay(r.from) : `${shortDay(r.from)} – ${shortDay(r.to)}`) : 'all data')
const held = (m) => (m >= 1440 ? `${(m / 1440).toFixed(1)}d` : m >= 60 ? `${Math.floor(m / 60)}h ${Math.round(m % 60)}m` : `${Math.round(m)}m`)

/** An override value as the command line takes it (Python literal). */
const literal = (v) => (typeof v === 'string' ? v : v === true ? 'True' : v === false ? 'False' : v === null ? 'None' : JSON.stringify(v))
const lines = (text) => text.split('\n').map((s) => s.trim()).filter(Boolean)

/** The form values that would repeat a run. */
function draftFrom(run) {
  return {
    algo: run.algo,
    kind: run.kind,
    start: run.source === 'dashboard' ? (run.from ?? '') : '',
    end: run.source === 'dashboard' ? (run.to ?? '') : '',
    overrides: (run.set.length ? run.set : Object.entries(run.overrides).map(([k, v]) => `${k}=${literal(v)}`)).join('\n'),
    grid: run.grid.join('\n'),
  }
}

function RunForm({ draft, algos, titles, data, pending, onSubmit, onClose }) {
  const [f, setF] = useState({ kind: 'run', start: '', end: '', overrides: '', grid: '', ...draft })
  const set = (k) => (e) => setF((s) => ({ ...s, [k]: e?.target ? e.target.value : e }))
  const noData = !data?.symbols?.length
  const sweepNeedsGrid = f.kind === 'sweep' && !lines(f.grid).length
  return (
    <ConfirmDialog
      open
      title="New backtest"
      tone="primary"
      confirmLabel={f.kind === 'sweep' ? 'Run sweep' : 'Run backtest'}
      loading={pending}
      disabled={noData || !f.algo || sweepNeedsGrid}
      onClose={onClose}
      onConfirm={() =>
        onSubmit({
          algo: f.algo,
          kind: f.kind,
          start: f.start || null,
          end: f.end || null,
          overrides: lines(f.overrides),
          grid: f.kind === 'sweep' ? lines(f.grid) : [],
        })
      }
    >
      <div className="flex flex-col gap-3 text-ink">
        <p className="text-xs text-ink-2">
          Replays the unmodified algo on simulated time against the saved 1-minute bars. Nothing touches the broker.
        </p>
        <div className="grid grid-cols-[1fr_auto] items-end gap-3">
          <Field label="Algo">
            <select className={clsx(inputClass, 'font-sans')} value={f.algo ?? ''} onChange={set('algo')}>
              {algos.map((a) => (
                <option key={a.key} value={a.key}>
                  {titles[a.key] ?? a.key}
                </option>
              ))}
            </select>
          </Field>
          <Segmented
            value={f.kind}
            onChange={set('kind')}
            className="mb-0.5"
            options={[
              { value: 'run', label: 'One run' },
              { value: 'sweep', label: 'Sweep' },
            ]}
          />
        </div>
        <div className="grid grid-cols-2 gap-3">
          <Field label="From" hint="blank = all data">
            <input type="date" className={inputClass} value={f.start} min={data?.first_day ?? undefined} max={data?.last_day ?? undefined} onChange={set('start')} />
          </Field>
          <Field label="To">
            <input type="date" className={inputClass} value={f.end} min={data?.first_day ?? undefined} max={data?.last_day ?? undefined} onChange={set('end')} />
          </Field>
        </div>
        <Field label="Overrides" hint="one NAME=value per line">
          <textarea
            rows={3}
            className={clsx(inputClass, 'h-auto py-2')}
            placeholder={'STOP_VOL_MULT=2.0\nsim.edge=0.2\nenv.TTR_SESSIONS=RTH,EXT'}
            value={f.overrides}
            onChange={set('overrides')}
            spellCheck={false}
          />
        </Field>
        {f.kind === 'sweep' && (
          <Field label="Grid" hint="every combination is run">
            <textarea
              rows={3}
              className={clsx(inputClass, 'h-auto py-2')}
              placeholder={'STOP_VOL_MULT=1.0,1.5,2.0\nsim.edge=0,0.1,0.2'}
              value={f.grid}
              onChange={set('grid')}
              spellCheck={false}
            />
          </Field>
        )}
        {noData ? (
          <p className="text-xs text-loss">
            No bars saved yet. From <code className="num">backend/</code> run <code className="num">python -m backtest fetch --scanner --days 20</code>.
          </p>
        ) : (
          <div className="text-xs text-ink-3">
            <p>
              Data: {data.symbols.length} symbols, {dataSpan(data.first_day, data.last_day)}, {sessionsLabel(data)}.
            </p>
            <ul className="mt-1 list-disc space-y-0.5 pl-4">
              {limits(f.algo, data).map((t) => (
                <li key={t}>{t}</li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </ConfirmDialog>
  )
}

function Stat({ label, value, sub, valueClass, title }) {
  return (
    <div className="min-w-0 rounded-lg bg-surface-2 px-3 py-2" title={title}>
      <div className="truncate text-[10px] font-medium tracking-wide text-ink-3 uppercase">{label}</div>
      <div className={clsx('num truncate text-base font-semibold', valueClass ?? 'text-ink')}>{value}</div>
      <div className="num truncate text-[11px] text-ink-3">{sub ?? ' '}</div>
    </div>
  )
}

/** Net P&L per category as bars diverging from a shared zero line. `rows` = [{ label, pnl, trades }]. */
function PnlBars({ title, rows, more }) {
  const max = Math.max(1, ...rows.map((r) => Math.abs(r.pnl)))
  return (
    <div className="min-w-0">
      <h4 className="mb-1.5 text-[11px] font-medium tracking-wide text-ink-3 uppercase">{title}</h4>
      {rows.map((r) => {
        const w = (Math.abs(r.pnl) / max) * 50
        return (
          <div key={r.label} className="grid grid-cols-[72px_1fr_76px] items-center gap-2 py-0.5 text-xs" title={`${r.trades} trade${r.trades === 1 ? '' : 's'}`}>
            <span className="truncate font-medium text-ink-2">
              {r.label} <span className="num font-normal text-ink-3">{r.trades}</span>
            </span>
            <div className="relative h-2.5">
              <div className="absolute inset-y-[-3px] left-1/2 w-px bg-ink-3/60" />
              <div
                className={clsx('absolute inset-y-0', r.pnl >= 0 ? 'rounded-r-[4px] bg-gain' : 'rounded-l-[4px] bg-loss')}
                style={{ width: `max(${w}%, 2px)`, left: r.pnl >= 0 ? '50%' : `calc(50% - max(${w}%, 2px))` }}
              />
            </div>
            <span className={clsx('num text-right', tone(r.pnl))}>{money(r.pnl, { sign: true })}</span>
          </div>
        )
      })}
      {more > 0 && <p className="mt-1 text-[11px] text-ink-3">+ {more} more symbols</p>}
    </div>
  )
}

const th = 'px-3 py-2 font-medium whitespace-nowrap'

function SortHead({ col, sort, onSort, right, children }) {
  const active = sort.key === col
  return (
    <th className={clsx(th, right && 'text-right')} aria-sort={active ? (sort.dir > 0 ? 'ascending' : 'descending') : undefined}>
      <button className={clsx('uppercase hover:text-ink', active && 'text-ink')} onClick={() => onSort({ key: col, dir: active ? -sort.dir : col === 'entry_time' ? 1 : -1 })}>
        {children}
        {active ? (sort.dir > 0 ? ' ↑' : ' ↓') : ''}
      </button>
    </th>
  )
}

const sorted = (rows, sort, get) => [...rows].sort((a, b) => (get(a) > get(b) ? 1 : get(a) < get(b) ? -1 : 0) * sort.dir)

function TradesTable({ trades, multiDay, selected, onSelect }) {
  const [sort, setSort] = useState({ key: 'entry_time', dir: 1 })
  const rows = useMemo(() => sorted(trades, sort, (t) => t[sort.key]), [trades, sort])
  const stamp = (iso, day) => `${day ? `${shortDay(dayOf(iso))} ` : ''}${timeET(iso)}`
  // "Oct 19 09:51 – 10:01"; the exit's date only when it differs.
  const when = (t) =>
    `${stamp(t.entry_time, multiDay)} – ${t.exit_time ? stamp(t.exit_time, dayOf(t.exit_time) !== dayOf(t.entry_time)) : 'open'}`
  const head = { sort, onSort: setSort }
  return (
    <div className="max-h-[320px] overflow-auto rounded-lg border border-line">
      <table className="w-full min-w-[620px] text-sm">
        <thead className="sticky top-0 bg-surface">
          <tr className="text-left text-[11px] tracking-wide text-ink-3">
            <SortHead col="symbol" {...head}>Symbol</SortHead>
            <SortHead col="side" {...head}>Side</SortHead>
            <SortHead col="shares" right {...head}>Shares</SortHead>
            <SortHead col="entry_time" {...head}>In – out (ET)</SortHead>
            <th className={clsx(th, 'text-right uppercase')}>Entry</th>
            <th className={clsx(th, 'text-right uppercase')}>Exit</th>
            <SortHead col="pnl" right {...head}>Net P&amp;L</SortHead>
            <SortHead col="minutes" right {...head}>Held</SortHead>
            <SortHead col="exit_type" {...head}>Closed by</SortHead>
          </tr>
        </thead>
        <tbody>
          {rows.map((t) => (
            <tr
              key={`${t.symbol}${t.entry_time}`}
              onClick={() => onSelect(t)}
              aria-selected={t === selected}
              className={clsx('cursor-pointer border-t border-line hover:bg-surface-2', t === selected && 'bg-surface-2')}
            >
              <td className="px-3 py-1.5 font-semibold">{t.symbol}</td>
              <td className={clsx('px-3 py-1.5 text-xs font-semibold', t.side === 'long' ? 'text-long' : 'text-short')}>{t.side.toUpperCase()}</td>
              <td className="num px-3 py-1.5 text-right">{qty(t.shares)}</td>
              <td className="num px-3 py-1.5 text-xs whitespace-nowrap text-ink-2">{when(t)}</td>
              <td className="num px-3 py-1.5 text-right">{price(t.entry_price)}</td>
              <td className="num px-3 py-1.5 text-right">{price(t.exit_price)}</td>
              <td className={clsx('num px-3 py-1.5 text-right font-semibold', tone(t.pnl))} title={`after ${money(t.fees)} fees`}>
                {money(t.pnl, { sign: true })}
              </td>
              <td className="num px-3 py-1.5 text-right text-xs text-ink-2">{t.exit_time ? held(t.minutes) : '—'}</td>
              <td className="px-3 py-1.5 whitespace-nowrap">{t.exit_type === 'OPEN' ? <Badge tone="warn">still open</Badge> : <span className="text-xs text-ink-2">{t.exit_type}</span>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function RunResult({ run }) {
  const s = run.summary
  const [picked, setPicked] = useState(null)
  const closed = useMemo(
    () => run.trades.filter((t) => t.exit_time).sort((a, b) => a.exit_time.localeCompare(b.exit_time)),
    [run.trades],
  )
  const days = useMemo(() => {
    const count = {}
    for (const t of closed) count[dayOf(t.exit_time)] = (count[dayOf(t.exit_time)] ?? 0) + 1
    return Object.entries(s.daily_pnl ?? {}).map(([day, pnl]) => ({ day, pnl, trades: count[day] ?? 0 }))
  }, [closed, s.daily_pnl])
  const bySymbol = useMemo(() => {
    const m = {}
    for (const t of closed) {
      m[t.symbol] ??= { label: t.symbol, pnl: 0, trades: 0 }
      m[t.symbol].pnl += t.pnl
      m[t.symbol].trades += 1
    }
    return Object.values(m).sort((a, b) => Math.abs(b.pnl) - Math.abs(a.pnl))
  }, [closed])

  if (!run.trades.length)
    return (
      <Empty icon={FlaskConical} title="No trades in this backtest">
        The algo never entered over {range(run)}. Its per-day logs are in backend/backtest/results/{run.id}/.
      </Empty>
    )
  const selected = picked && run.trades.includes(picked) ? picked : (closed[0] ?? run.trades[0])
  const wins = closed.filter((t) => t.pnl > 0).length

  return (
    <div className="flex flex-col gap-4">
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 2xl:grid-cols-8">
        <Stat label="Net P&L" value={money(s.net_pnl, { sign: true })} valueClass={tone(s.net_pnl)} sub={`after ${money(s.fees)} fees`} />
        <Stat label="Trades" value={s.trades} sub={`${wins} won · ${s.trades - wins} lost`} />
        <Stat label="Win rate" value={s.win_rate != null ? pct(s.win_rate, { digits: 0 }) : '—'} sub={`avg hold ${s.avg_minutes != null ? held(s.avg_minutes) : '—'}`} />
        <Stat label="Profit factor" value={num(s.profit_factor)} sub="gross win / gross loss" valueClass={s.profit_factor != null && s.profit_factor < 1 ? 'text-loss' : undefined} />
        <Stat label="Avg trade" value={money(s.avg_trade, { sign: true })} valueClass={tone(s.avg_trade)} sub={`${money(s.avg_win, { sign: true })} / ${money(s.avg_loss, { sign: true })}`} title="Average win / average loss" />
        <Stat label="Max drawdown" value={money(s.max_drawdown)} sub="peak to trough, closed trades" />
        <Stat label="Best / worst day" value={money(s.best_day, { sign: true })} sub={`${money(s.worst_day, { sign: true })} worst · ${s.days_traded} days`} />
        <Stat label="Sharpe" value={num(s.sharpe)} sub="annualized, daily P&L" title="Needs a few weeks of days to mean anything" />
      </div>
      {s.open_positions > 0 && (
        <p className="text-xs text-warn">
          {s.open_positions} position{s.open_positions === 1 ? '' : 's'} still open at the end ({money(s.open_pnl, { sign: true })} unrealized), not counted above.
        </p>
      )}

      {closed.length > 0 && (
        <div className={clsx('grid grid-cols-[minmax(0,1fr)] gap-4', days.length > 1 && 'xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]')}>
          <figure className="min-w-0">
            <figcaption className="mb-1 text-[11px] font-medium tracking-wide text-ink-3 uppercase">Cumulative net P&amp;L, by trade</figcaption>
            <EquityChart trades={closed} selected={selected} onSelect={setPicked} />
          </figure>
          {days.length > 1 && (
            <figure className="min-w-0">
              <figcaption className="mb-1 text-[11px] font-medium tracking-wide text-ink-3 uppercase">Net P&amp;L per day</figcaption>
              <DailyPnlChart days={days} />
            </figure>
          )}
        </div>
      )}

      {closed.length > 0 && (
        <div className="grid grid-cols-[minmax(0,1fr)] gap-x-8 gap-y-4 md:grid-cols-3">
          <PnlBars title="By symbol" rows={bySymbol.slice(0, 8)} more={bySymbol.length - 8} />
          <PnlBars title="Closed by" rows={Object.entries(s.exits ?? {}).map(([label, e]) => ({ label, ...e }))} />
          <PnlBars
            title="By side"
            rows={[
              { label: 'Long', ...s.long },
              { label: 'Short', ...s.short },
            ].filter((r) => r.trades)}
          />
        </div>
      )}

      <div className="grid grid-cols-[minmax(0,1fr)] gap-4 xl:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <TradesTable trades={run.trades} multiDay={days.length > 1} selected={selected} onSelect={setPicked} />
        <figure className="min-w-0">
          <figcaption className="mb-1 flex items-baseline gap-2 text-[11px] font-medium tracking-wide text-ink-3 uppercase">
            {selected.symbol} {selected.side} · {shortDay(dayOf(selected.entry_time))}
            <span className={clsx('num normal-case', tone(selected.pnl))}>{money(selected.pnl, { sign: true })}</span>
          </figcaption>
          <TradeChart key={`${selected.symbol}${selected.entry_time}`} trade={selected} />
        </figure>
      </div>
    </div>
  )
}

function SweepResult({ run }) {
  const [sort, setSort] = useState({ key: 'net_pnl', dir: -1 })
  const rows = useMemo(
    () => sorted(run.rows, sort, (r) => (sort.key.startsWith('p:') ? r.params[sort.key.slice(2)] : r.summary[sort.key]) ?? -Infinity),
    [run.rows, sort],
  )
  const max = Math.max(1, ...run.rows.map((r) => Math.abs(r.summary.net_pnl)))
  const head = { sort, onSort: setSort }
  const profitable = run.rows.filter((r) => r.summary.net_pnl > 0).length
  return (
    <div className="flex flex-col gap-2">
      <p className="text-xs text-ink-2">
        {run.rows.length} combinations, {profitable} profitable. Prefer settings that hold up across <code className="num">sim.edge</code>, not the single best row.
      </p>
      <div className="max-h-[480px] overflow-auto rounded-lg border border-line">
        <table className="w-full min-w-[720px] text-sm">
          <thead className="sticky top-0 bg-surface">
            <tr className="text-left text-[11px] tracking-wide text-ink-3">
              {run.params.map((p) => (
                <SortHead key={p} col={`p:${p}`} {...head}>
                  <span className="num normal-case">{p}</span>
                </SortHead>
              ))}
              <SortHead col="net_pnl" {...head}>Net P&amp;L</SortHead>
              <SortHead col="trades" right {...head}>Trades</SortHead>
              <SortHead col="win_rate" right {...head}>Win</SortHead>
              <SortHead col="avg_trade" right {...head}>Avg</SortHead>
              <SortHead col="profit_factor" right {...head}>PF</SortHead>
              <SortHead col="max_drawdown" right {...head}>Max DD</SortHead>
              <SortHead col="sharpe" right {...head}>Sharpe</SortHead>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => {
              const s = r.summary
              const w = (Math.abs(s.net_pnl) / max) * 50
              return (
                <tr key={JSON.stringify(r.params)} className="border-t border-line">
                  {run.params.map((p) => (
                    <td key={p} className="num px-3 py-1.5">
                      {literal(r.params[p])}
                    </td>
                  ))}
                  <td className="px-3 py-1.5">
                    <div className="grid grid-cols-[84px_minmax(80px,1fr)] items-center gap-2">
                      <span className={clsx('num text-right font-semibold', tone(s.net_pnl))}>{money(s.net_pnl, { sign: true })}</span>
                      <div className="relative h-2.5">
                        <div className="absolute inset-y-[-3px] left-1/2 w-px bg-ink-3/60" />
                        <div
                          className={clsx('absolute inset-y-0', s.net_pnl >= 0 ? 'rounded-r-[4px] bg-gain' : 'rounded-l-[4px] bg-loss')}
                          style={{ width: `max(${w}%, 2px)`, left: s.net_pnl >= 0 ? '50%' : `calc(50% - max(${w}%, 2px))` }}
                        />
                      </div>
                    </div>
                  </td>
                  <td className="num px-3 py-1.5 text-right">
                    {s.trades}
                    {r.errors > 0 && <Badge tone="loss" className="ml-1.5" title="Days that ended in an error">{r.errors} err</Badge>}
                  </td>
                  <td className="num px-3 py-1.5 text-right">{s.win_rate != null ? pct(s.win_rate, { digits: 0 }) : '—'}</td>
                  <td className={clsx('num px-3 py-1.5 text-right', tone(s.avg_trade))}>{money(s.avg_trade, { sign: true })}</td>
                  <td className="num px-3 py-1.5 text-right">{num(s.profit_factor)}</td>
                  <td className="num px-3 py-1.5 text-right">{money(s.max_drawdown)}</td>
                  <td className="num px-3 py-1.5 text-right">{num(s.sharpe)}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </div>
  )
}

function Console({ lines: text }) {
  if (!text?.length) return null
  return <pre className="num max-h-56 overflow-auto rounded-lg bg-surface-2 p-3 text-[11px] whitespace-pre-wrap text-ink-2">{text.join('\n')}</pre>
}

function Detail({ id, titles, busy, onAgain, onStop, onDelete }) {
  const { data: run, isLoading, error } = useBacktest(id)
  if (isLoading) return <Spinner label="Loading backtest…" />
  if (!run) return <Empty icon={FlaskConical} title="Backtest unavailable">{error?.message}</Empty>
  const chips = run.set.length ? run.set : Object.entries(run.overrides).map(([k, v]) => `${k}=${literal(v)}`)
  return (
    <div className="flex min-w-0 flex-col gap-3">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold">{titles[run.algo] ?? run.algo}</h3>
        <Badge>{run.kind === 'sweep' ? `Sweep${run.combos ? ` · ${run.combos}` : ''}` : 'Run'}</Badge>
        <Badge tone={STATUS[run.status].tone}>{STATUS[run.status].label}</Badge>
        <span className="text-xs text-ink-3">
          {range(run)} · started {ago(run.started)}
        </span>
        <div className="ml-auto flex items-center gap-1.5">
          {run.status === 'running' && run.source === 'dashboard' ? (
            <Button size="sm" variant="outline" disabled={busy} onClick={() => onStop(run)}>
              <Square size={12} /> Stop
            </Button>
          ) : (
            <>
              <Button size="sm" variant="outline" onClick={() => onAgain(run)} title="Open the form with these settings">
                <RotateCcw size={12} /> Tweak &amp; rerun
              </Button>
              {run.status !== 'running' && (
                <Button size="sm" variant="ghost" className="w-7 px-0" onClick={() => onDelete(run)} aria-label="Delete this backtest" title="Delete">
                  <Trash2 size={13} />
                </Button>
              )}
            </>
          )}
        </div>
      </div>
      {(chips.length > 0 || run.grid.length > 0) && (
        <div className="flex flex-wrap gap-1">
          {chips.map((c) => (
            <span key={c} className="num rounded bg-surface-3 px-1.5 py-0.5 text-[11px] text-ink-2">{c}</span>
          ))}
          {run.grid.map((c) => (
            <span key={c} className="num rounded bg-accent/15 px-1.5 py-0.5 text-[11px] text-ink-2" title="Swept">{c}</span>
          ))}
        </div>
      )}
      {run.errors.length > 0 && (
        <div className="rounded-lg bg-loss/10 px-3 py-2 text-xs text-loss">
          {run.errors.slice(0, 4).map((e) => (
            <p key={e} className="num break-words">{e}</p>
          ))}
        </div>
      )}
      {run.status === 'running' ? (
        <>
          <Spinner label={run.kind === 'sweep' ? 'Running the grid…' : 'Replaying trading days…'} />
          <Console lines={run.console} />
        </>
      ) : run.kind === 'sweep' && run.rows?.length ? (
        <SweepResult run={run} />
      ) : run.kind === 'run' && run.summary ? (
        <RunResult key={run.id} run={run} />
      ) : (
        <>
          <Empty icon={FlaskConical} title={run.status === 'stopped' ? 'Stopped before it finished' : 'No results were written'}>
            {run.source === 'cli' ? 'Started on the command line; it may still be running or was interrupted.' : null}
          </Empty>
          <Console lines={run.console} />
        </>
      )}
    </div>
  )
}

/**
 * Backtests: result folders written by `python -m backtest` (or started
 * here), with the run's statistics, equity curve, daily P&L, breakdowns and
 * each trade drawn on the bars it was simulated on. `draft` (owned by App,
 * so an algo card can open it) is the new-backtest form's initial values.
 */
export default function BacktestPanel({ query, titles, draft, onDraft }) {
  const toast = useToast()
  const action = useBacktestAction()
  const [picked, setPicked] = useState(null)
  const [removing, setRemoving] = useState(null)
  const runs = query.data?.runs ?? []
  const algos = query.data?.algos ?? []
  const data = query.data?.data
  const current = runs.find((r) => r.id === picked) ?? runs[0]
  const fail = (e) => toast('error', e.message)

  return (
    <Card
      title="Backtests"
      icon={FlaskConical}
      actions={
        <>
          {data?.symbols?.length ? (
            <span className="hidden text-[11px] text-ink-3 sm:inline">
              bars: {data.symbols.length} symbols · {dataSpan(data.first_day, data.last_day)} · {sessionsLabel(data)}
            </span>
          ) : null}
          <Button size="sm" variant="primary" disabled={!algos.length} onClick={() => onDraft({ algo: current?.algo ?? algos[0]?.key })}>
            <Play size={12} /> New backtest
          </Button>
        </>
      }
      bodyClassName="p-3"
    >
      {query.isLoading ? (
        <Spinner label="Loading backtests…" />
      ) : query.isError ? (
        <Empty icon={FlaskConical} title="Backtests unavailable">{query.error.message}</Empty>
      ) : runs.length === 0 ? (
        <Empty icon={FlaskConical} title="No backtests yet">
          Run one with New backtest, or from backend/ with python -m backtest run top_trade_rate. Results show up here.
        </Empty>
      ) : (
        <div className="grid grid-cols-[minmax(0,1fr)] gap-4 lg:grid-cols-[250px_minmax(0,1fr)]">
          <ul className="flex max-h-[260px] flex-col gap-1 overflow-y-auto lg:max-h-[760px]" aria-label="Backtests, newest first">
            {runs.map((r) => (
              <li key={r.id}>
                <button
                  onClick={() => setPicked(r.id)}
                  aria-current={r === current}
                  className={clsx('w-full rounded-lg border px-2.5 py-2 text-left', r === current ? 'border-accent/50 bg-surface-2' : 'border-transparent hover:bg-surface-2')}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate text-xs font-semibold">{titles[r.algo] ?? r.algo}</span>
                    {r.status === 'done' ? (
                      <span className={clsx('num text-xs font-semibold', tone(r.headline?.net_pnl))}>{money(r.headline?.net_pnl, { sign: true })}</span>
                    ) : (
                      <Badge tone={STATUS[r.status].tone}>{STATUS[r.status].label}</Badge>
                    )}
                  </div>
                  <div className="mt-0.5 flex items-center justify-between gap-2 text-[11px] text-ink-3">
                    <span className="truncate">
                      {r.kind === 'sweep' ? `sweep, best of ${r.combos ?? '?'}` : r.headline ? `${r.headline.trades} trades` : 'run'} · {range(r)}
                    </span>
                    <span className="whitespace-nowrap">{ago(r.started)}</span>
                  </div>
                </button>
              </li>
            ))}
          </ul>
          <Detail
            key={current.id}
            id={current.id}
            titles={titles}
            busy={action.isPending}
            onAgain={(run) => onDraft(draftFrom(run))}
            onStop={(run) => action.mutate({ action: 'stop', id: run.id }, { onSuccess: () => toast('success', 'Backtest stopped'), onError: fail })}
            onDelete={setRemoving}
          />
        </div>
      )}
      {draft && (
        <RunForm
          draft={draft}
          algos={algos}
          titles={titles}
          data={data}
          pending={action.isPending}
          onClose={() => onDraft(null)}
          onSubmit={(body) =>
            action.mutate(
              { action: 'start', body },
              {
                onSuccess: (d) => {
                  setPicked(d.id)
                  onDraft(null)
                  toast('success', `${titles[body.algo] ?? body.algo} ${body.kind === 'sweep' ? 'sweep' : 'backtest'} started`)
                },
                onError: fail,
              },
            )
          }
        />
      )}
      {removing && (
        <ConfirmDialog
          open
          title="Delete this backtest?"
          confirmLabel="Delete"
          loading={action.isPending}
          onClose={() => setRemoving(null)}
          onConfirm={() =>
            action.mutate({ action: 'delete', id: removing.id }, { onSuccess: () => toast('success', 'Backtest deleted'), onError: fail, onSettled: () => setRemoving(null) })
          }
        >
          Removes <code className="num break-all">backend/backtest/results/{removing.id}</code> (summary, trades and logs). The bar data is kept.
        </ConfirmDialog>
      )}
    </Card>
  )
}
