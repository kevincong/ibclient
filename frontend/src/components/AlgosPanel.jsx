import { useEffect, useMemo, useRef, useState } from 'react'
import clsx from 'clsx'
import { Bot, Check, Database, FlaskConical, OctagonX, Play, ScrollText, Square, Terminal, X } from 'lucide-react'
import { useAlgoAction, useAlgoLog } from '../lib/hooks'
import { ago, money, tone } from '../lib/format'
import { useToast } from '../lib/toast'
import { Badge, Button, Card, ConfirmDialog, Empty, Segmented, Spinner, StaleNote } from './ui'

const KIND = {
  order: { label: 'ORDER', tone: 'neutral' },
  fill: { label: 'FILL', tone: 'accent' },
  exit: { label: 'EXIT', tone: 'accent' },
  risk: { label: 'RISK', tone: 'warn' },
  error: { label: 'ERROR', tone: 'loss' },
  skip: { label: 'SKIP', tone: null },
  info: { label: 'INFO', tone: null },
}
const TRADE_KINDS = new Set(['order', 'fill', 'exit', 'risk', 'error'])

function CopyCommand({ script }) {
  const [done, setDone] = useState(false)
  const cmd = `python backend/algo/${script}`
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(cmd)
      setDone(true)
      setTimeout(() => setDone(false), 1500)
    } catch {
      // clipboard blocked; the command is visible anyway
    }
  }
  return (
    <Button size="sm" variant="ghost" className="w-7 px-0" onClick={copy} title={`Copy: ${cmd}`} aria-label="Copy run command">
      {done ? <Check size={13} className="text-gain" /> : <Terminal size={13} />}
    </Button>
  )
}

function AlgoCard({ algo, session, onOpen, onAction, onBacktest, pending, busy }) {
  const run = algo.last_run
  const sessions = algo.active_sessions ?? algo.sessions
  const inWindow = session && sessions.includes(session)
  const c = run?.counts ?? {}
  return (
    <div className={clsx('flex flex-col gap-2.5 rounded-xl border bg-surface p-3.5', algo.running ? 'border-accent/40' : 'border-line')}>
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <h3 className="truncate text-sm font-semibold">{algo.title}</h3>
          <p className="flex items-center gap-1.5 text-[11px] text-ink-3">
            <StageBadge algo={algo} />
            <StaleEnvBadge algo={algo} />
            {algo.style} · {algo.horizon}
          </p>
        </div>
        {pending ? (
          <Badge tone="warn">
            <span className="size-1.5 animate-pulse rounded-full bg-warn" /> {pending}
          </Badge>
        ) : algo.running ? (
          <Badge tone="gain" title={`pid ${algo.pid}`}>
            <span className="size-1.5 animate-pulse rounded-full bg-gain" /> Running
          </Badge>
        ) : (
          <Badge>Stopped</Badge>
        )}
      </div>

      <p className="line-clamp-2 text-xs text-ink-2" title={algo.summary}>
        {algo.summary}
      </p>

      {algo.symbols?.length > 0 && (
        <p className="truncate font-mono text-[11px] text-ink-3" title={algo.symbols.join(', ')}>
          Symbols: {algo.symbols.length > 9 ? algo.symbols.length : algo.symbols.join(', ')}
        </p>
      )}

      {Object.entries(algo.run_env ?? {}).map(([name, value]) => (
        <p
          key={name}
          className="truncate font-mono text-[11px] text-ink-3"
          title={`Every start sets ${name}=${value}`}
        >
          {name}: {value.split(',').length > 3 ? `${value.split(',').length} symbols` : value}
        </p>
      ))}

      <ProtectionWarning algo={algo} />

      <div className="flex flex-wrap items-center gap-1">
        {(algo.configurable_sessions ?? sessions).map((s) => {
          const on = sessions.includes(s)
          return (
            <span
              key={s}
              title={on ? `Trades ${s}` : `${s} off for this run`}
              className={clsx(
                'rounded px-1.5 py-0.5 text-[10px] font-semibold',
                !on ? 'bg-surface-2 text-ink-3 line-through opacity-60' : s === session ? 'bg-accent/15 text-accent' : 'bg-surface-3 text-ink-2',
              )}
            >
              {s}
            </span>
          )
        })}
        <span className="ml-auto text-[11px] text-ink-3">{inWindow ? 'in trading window' : 'outside its sessions'}</span>
      </div>

      {run ? (
        <>
          <div className="num grid grid-cols-4 gap-1 rounded-lg bg-surface-2 px-2 py-1.5 text-center">
            {[
              ['Orders', c.order],
              ['Fills', c.fill],
              ['Exits', c.exit],
              ['Errors', c.error],
            ].map(([k, v]) => (
              <div key={k}>
                <div className={clsx('text-sm font-semibold', k === 'Errors' && v ? 'text-loss' : 'text-ink')}>{v ?? 0}</div>
                <div className="font-sans text-[10px] text-ink-3 uppercase">{k}</div>
              </div>
            ))}
          </div>
          <div className="flex items-center justify-between text-[11px] text-ink-3">
            <span title={`Run started ${new Date(run.started_at).toLocaleString()}`}>Last activity {ago(run.last_activity)}</span>
            <span title="Sum of realized P&L reported in this run's exit log lines (approximate)">
              Logged P&L <span className={clsx('num font-semibold', tone(run.realized))}>{money(run.realized, { sign: true })}</span>
            </span>
          </div>
          {run.last_line && <p className="num truncate rounded-md border border-line px-2 py-1 text-[11px] text-ink-2" title={run.last_line.text}>{run.last_line.text}</p>}
        </>
      ) : (
        <p className="text-xs text-ink-3">Never run on this machine.</p>
      )}

      <div className="mt-auto flex items-center gap-1.5 pt-1">
        {algo.running ? (
          <>
            <Button size="sm" variant="outline" className="flex-1" disabled={busy || !!pending} onClick={() => onAction(algo, 'stop')}>
              <Square size={12} /> Stop
            </Button>
            {algo.trades !== false && (
              <Button size="sm" variant="danger" className="flex-1" disabled={busy || !!pending} onClick={() => onAction(algo, 'flatten')}>
                <OctagonX size={13} /> Stop &amp; flatten
              </Button>
            )}
          </>
        ) : (
          <>
            <Button size="sm" variant="primary" className="flex-1" disabled={busy} onClick={() => onAction(algo, 'start')}>
              <Play size={12} /> Start
            </Button>
            <CopyCommand script={algo.script} />
          </>
        )}
        {onBacktest && (
          <Button size="sm" variant="ghost" className="w-7 px-0" onClick={onBacktest} title="Backtest this algo" aria-label={`Backtest ${algo.title}`}>
            <FlaskConical size={13} />
          </Button>
        )}
        <Button size="sm" variant="outline" disabled={!run} onClick={() => onOpen(algo)} aria-label={`${algo.title} log`}>
          <ScrollText size={13} /> Log
        </Button>
      </div>
    </div>
  )
}

/** One data recorder (`trades: false`): whether it runs, its own status line,
 * and when it last wrote. Amber when it has been quiet too long in a session
 * it should be recording: recordings can't be backfilled. */
function RecorderRow({ algo, onOpen, onAction, pending, busy }) {
  const rec = algo.recording
  const status = algo.last_run?.last_line?.text
  const stale = rec?.stale
  return (
    <div
      className={clsx(
        'flex flex-wrap items-center gap-x-3 gap-y-1.5 rounded-lg border px-3 py-2',
        stale ? 'border-warn/60 bg-warn/5' : 'border-line bg-surface',
      )}
    >
      <div className="flex min-w-0 flex-1 basis-56 items-center gap-2">
        <span className="truncate text-sm font-semibold" title={algo.summary}>
          {algo.title}
        </span>
        {pending ? (
          <Badge tone="warn">{pending}</Badge>
        ) : algo.running ? (
          <Badge tone="gain">
            <span className="size-1.5 animate-pulse rounded-full bg-gain" /> Running
          </Badge>
        ) : (
          <Badge tone={rec?.expected ? 'loss' : 'neutral'}>Stopped</Badge>
        )}
        <span className="text-[11px] text-ink-3">{algo.sessions.join(' · ')}</span>
      </div>
      <div className="flex min-w-0 flex-1 basis-64 items-center gap-3 text-[11px]">
        {rec && (
          // Recorders only: a tool such as the Discord notifier writes no data files.
          <span
            className={clsx('whitespace-nowrap', stale ? 'font-semibold text-warn' : 'text-ink-3')}
            title={rec.last_write ? `Last file written ${new Date(rec.last_write).toLocaleString()}` : 'Nothing recorded yet'}
          >
            {stale ? 'Not recording · ' : ''}wrote {ago(rec.last_write)}
          </span>
        )}
        {status && (
          <span className="num min-w-0 truncate text-ink-2" title={status}>
            {status}
          </span>
        )}
      </div>
      <div className="flex items-center gap-1.5">
        {algo.running ? (
          <Button size="sm" variant="outline" disabled={busy || !!pending} onClick={() => onAction(algo, 'stop')}>
            <Square size={12} /> Stop
          </Button>
        ) : (
          <Button size="sm" variant="primary" disabled={busy} onClick={() => onAction(algo, 'start')}>
            <Play size={12} /> Start
          </Button>
        )}
        <Button size="sm" variant="outline" disabled={!algo.last_run} onClick={() => onOpen(algo)} aria-label={`${algo.title} log`}>
          <ScrollText size={13} /> Log
        </Button>
      </div>
    </div>
  )
}

function LogDrawer({ algo, onClose, onSelectSymbol }) {
  const query = useAlgoLog(algo.key, algo.running)
  const { data, isLoading } = query
  const [filter, setFilter] = useState('trades')
  const [showSkips, setShowSkips] = useState(false)
  const scroller = useRef(null)
  const lines = useMemo(() => {
    const all = data?.lines ?? []
    if (filter === 'errors') return all.filter((l) => l.kind === 'error')
    if (filter === 'trades') return all.filter((l) => TRADE_KINDS.has(l.kind))
    return showSkips ? all : all.filter((l) => l.kind !== 'skip')
  }, [data, filter, showSkips])

  // Follow the tail unless the user scrolled up to read.
  useEffect(() => {
    const el = scroller.current
    if (el && el.scrollHeight - el.scrollTop - el.clientHeight < 80) el.scrollTop = el.scrollHeight
  }, [lines])
  useEffect(() => {
    const onKey = (e) => e.key === 'Escape' && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  return (
    <div className="fixed inset-0 z-40 flex justify-end bg-black/50" onClick={onClose}>
      <aside className="flex h-full w-[min(720px,100vw)] flex-col border-l border-line bg-surface shadow-2xl" onClick={(e) => e.stopPropagation()}>
        <header className="flex items-center gap-3 border-b border-line px-4 py-3">
          <div className="min-w-0 flex-1">
            <h3 className="flex items-center gap-2 font-semibold">
              {algo.title} {algo.running && <Badge tone="gain">live tail</Badge>}
            </h3>
            <p className="num truncate text-[11px] text-ink-3">{data?.file}</p>
          </div>
          <Button variant="ghost" size="sm" onClick={onClose} aria-label="Close log">
            <X size={16} />
          </Button>
        </header>
        <div className="flex flex-wrap items-center gap-3 border-b border-line px-4 py-2">
          <Segmented
            value={filter}
            onChange={setFilter}
            options={[
              { value: 'trades', label: 'Trades & risk' },
              { value: 'all', label: 'All' },
              { value: 'errors', label: 'Errors' },
            ]}
          />
          {filter === 'all' && (
            <label className="flex items-center gap-1.5 text-xs text-ink-2">
              <input type="checkbox" checked={showSkips} onChange={(e) => setShowSkips(e.target.checked)} className="accent-[var(--accent)]" />
              Show skipped candidates
            </label>
          )}
          <span className="ml-auto text-[11px] text-ink-3">last 400 lines</span>
        </div>
        <StaleNote query={query} what="log" />
        <div ref={scroller} className="min-h-0 flex-1 overflow-y-auto py-1">
          {isLoading ? (
            <Spinner label="Loading log…" />
          ) : !data ? (
            <Empty icon={ScrollText} title="Couldn't read the log">{query.error?.message}</Empty>
          ) : lines.length === 0 ? (
            <Empty icon={ScrollText} title="Nothing to show for this filter" />
          ) : (
            lines.map((l, i) => {
              const k = KIND[l.kind] ?? KIND.info
              return (
                <div key={i} className="grid grid-cols-[70px_52px_1fr] items-baseline gap-2 px-4 py-1 text-xs hover:bg-surface-2">
                  <span className="num text-ink-3">{l.time?.split(' ').pop()}</span>
                  {k.tone ? <Badge tone={k.tone} className="justify-center">{k.label}</Badge> : <span className="text-center text-[10px] text-ink-3">{k.label}</span>}
                  <span className={clsx('num break-words', l.kind === 'skip' || l.kind === 'info' ? 'text-ink-3' : 'text-ink')}>
                    {l.symbol ? (
                      <>
                        <button className="font-semibold text-accent hover:underline" onClick={() => onSelectSymbol(l.symbol)}>
                          [{l.symbol}]
                        </button>
                        {l.text.slice(l.symbol.length + 2)}
                      </>
                    ) : (
                      l.text
                    )}
                  </span>
                </div>
              )
            })
          )}
        </div>
      </aside>
    </div>
  )
}

const SESSION_LABEL = {
  RTH: 'Regular hours (9:30–16:00)',
  EXT: 'Pre-market & after-hours (4:00–9:30, 16:00–20:00)',
  OVERNIGHT: 'Overnight (20:00–4:00)',
}

function SessionPicker({ algo, value, onChange }) {
  const toggle = (s) => onChange(value.includes(s) ? value.filter((x) => x !== s) : algo.configurable_sessions.filter((x) => x === s || value.includes(x)))
  return (
    <fieldset className="mt-3 rounded-lg border border-line p-3">
      <legend className="px-1 text-[11px] font-medium text-ink-3 uppercase">Sessions to trade</legend>
      {algo.configurable_sessions.map((s) => (
        <label key={s} className="flex items-center gap-2 py-0.5 text-sm text-ink">
          <input type="checkbox" checked={value.includes(s)} onChange={() => toggle(s)} className="accent-[var(--accent)]" />
          {SESSION_LABEL[s] ?? s}
        </label>
      ))}
      {value.some((s) => s !== 'RTH') && (
        <p className="mt-1.5 text-xs text-warn">
          Outside RTH: half-size positions, software-managed stops (checked every 5 s, can slip on gaps), tighter spread gate.
          {value.includes('OVERNIGHT') && ' Overnight needs IB overnight trading permission.'}
        </p>
      )}
      {value.length === 0 && <p className="mt-1.5 text-xs text-loss">Pick at least one session.</p>}
    </fieldset>
  )
}

// Lifecycle stage from the research process (backend ALGOS[].stage).
const STAGE_TONE = { paper: 'warn', running: 'gain', retired: 'loss', idea: 'neutral', backtest: 'neutral', tool: 'neutral' }
const UNPROVEN = ['retired', 'idea', 'backtest']

function StageBadge({ algo }) {
  if (!algo.stage) return null
  return (
    <Badge tone={STAGE_TONE[algo.stage] ?? 'neutral'} title={algo.verdict}>
      {algo.stage}
    </Badge>
  )
}

// The registry's pinned run_env, or project code the algo imports, changed since
// this process started: the algo reads both once, so the change applies only
// after a restart.
function StaleEnvBadge({ algo }) {
  const stale = algo.run_env_stale ?? {}
  const code = algo.code_stale ?? []
  if (Object.keys(stale).length === 0 && code.length === 0) return null
  const title = [
    ...Object.entries(stale).map(
      ([name, v]) => `${name}: running ${v.running ?? '(unset)'} → ${v.current ?? '(unset)'}`,
    ),
    ...(code.length ? [`code changed since start:`, ...code.map((c) => `  ${c}`)] : []),
  ].join('\n')
  return (
    <Badge tone="warn" title={title}>
      restart to apply
    </Badge>
  )
}

// Owned positions whose working stops don't cover them exactly once: two live
// stops over-sell into the other side; none (where the algo uses broker stops)
// leaves the position exposed to an outage.
function ProtectionWarning({ algo }) {
  const bad = Object.entries(algo.protection ?? {}).filter(
    // 'pending': a fresh fill the account doesn't hold yet (or any more), no stop to expect
    ([, p]) => p.status === 'over' || (p.expected && p.status !== 'ok' && p.status !== 'pending'),
  )
  if (bad.length === 0) return null
  const text = { over: 'stops cover more than held', under: 'stops cover part', none: 'no stop' }
  return (
    <p className="rounded-md bg-loss/10 px-2 py-1.5 text-xs text-loss">
      {bad.map(([symbol, p]) => (
        <span key={symbol} className="block" title={p.orders.map((o) => `${o.orderType} #${o.orderId}`).join(', ')}>
          <b>{symbol}</b> {Math.abs(p.shares)} sh: {text[p.status]} ({p.covered} in {p.orders.length} order{p.orders.length === 1 ? '' : 's'})
        </span>
      ))}
    </p>
  )
}

function StageWarning({ algo }) {
  if (!UNPROVEN.includes(algo.stage)) return null
  return (
    <p className="mt-2 rounded-md bg-warn/10 px-2 py-1.5 text-xs text-warn">
      <b>{algo.stage === 'retired' ? 'Retired:' : 'Not tested to a pass:'}</b> {algo.verdict}
    </p>
  )
}

function Costs({ of: { costs } }) {
  if (!costs) return null
  return (
    <>
      {' '}
      It costs money to run: <b>{costs}</b>.
    </>
  )
}

const CONFIRM = {
  start: (a, live) => ({
    title: `Start ${a.title}?`,
    label: 'Start',
    tone: (live || a.stage === 'retired') && a.trades !== false && a.orders !== false ? 'danger' : 'primary',
    body: a.orders === false ? (
      <>
        Launches <code className="num">{a.script}</code> as a background process on this machine. It places <b>no orders</b>: it only
        works out and logs what it would hold, and keeps running until you stop it, even if the backend restarts.
        <Costs of={a} />
      </>
    ) : a.trades === false ? (
      <>
        Launches <code className="num">{a.script}</code> as a background process on this machine. It places <b>no orders</b>: it only
        reads and records during {a.sessions.join(' / ')}, and keeps running until you stop it, even if the backend restarts.
        <Costs of={a} />
      </>
    ) : (
      <>
        Launches <code className="num">{a.script}</code> as a background process on this machine. It trades the{' '}
        <b className={live ? 'text-loss' : undefined}>{live ? 'LIVE' : 'paper'}</b> account
        {a.configurable_sessions ? ' in the sessions picked below' : ` during ${a.sessions.join(' / ')}`} and keeps running until you
        stop it, even if the backend restarts.{' '}
        {/^(Multi|Overnight)/.test(a.horizon)
          ? 'It holds positions overnight, some for days.'
          : 'Positions are flattened before it would be outside its sessions.'}
        <Costs of={a} />
      </>
    ),
  }),
  stop: (a) => ({
    title: `Stop ${a.title}?`,
    label: 'Stop',
    tone: 'primary',
    body: a.trades === false ? (
      <>The recorder exits cleanly. What it saved so far is kept.</>
    ) : (
      <>
        The algo exits cleanly. Any positions it holds <b>stay open with their broker stops</b>; starting it again adopts them.
      </>
    ),
  }),
  flatten: (a) => ({
    title: `Stop ${a.title} and close its positions?`,
    label: 'Stop & flatten',
    tone: 'danger',
    body: (
      <>
        The algo closes <b>only the positions it opened</b> (other algos' and manual positions are untouched), cancels their exit
        orders, then exits. Outside regular hours closes are limit orders that may queue until the next session.
      </>
    ),
  }),
}

const DONE = {
  started: (a, d) => `${a.title} started (pid ${d.pid})${d.sessions ? ` for ${d.sessions.join(' + ')}` : ''}`,
  stopped: (a) => `${a.title} stopped`,
  stopping: (a) => `${a.title} is stopping…`,
  flattening: (a) => `${a.title} is closing its positions, then stopping`,
}

export default function AlgosPanel({ query, session, live, onSelectSymbol, backtestable, onBacktest }) {
  const toast = useToast()
  const action = useAlgoAction()
  const [confirm, setConfirm] = useState(null) // { algo, action }
  const [startSessions, setStartSessions] = useState([])
  // key -> { pid, label }: shown while that same process is still running.
  const [signalled, setSignalled] = useState({})
  const [open, setOpen] = useState(null)
  const all = query.data ?? []
  // Recorders (no orders) get their own section: their question is "is
  // today's data being saved?", not "is this making money?".
  const algos = all.filter((a) => a.trades !== false)
  const recorders = all.filter((a) => a.trades === false)
  const running = algos.filter((a) => a.running).length
  const act = (algo, kind) => {
    setStartSessions(algo.active_sessions ?? algo.sessions)
    setConfirm({ algo, action: kind })
  }
  // Keep the drawer's algo fresh as the list polls.
  const openAlgo = open && (all.find((a) => a.key === open.key) ?? open)

  return (
    <Card
      title="Algos"
      icon={Bot}
      actions={algos.length ? <Badge tone={running ? 'gain' : 'neutral'}>{running} running</Badge> : null}
      bodyClassName="p-3"
    >
      {query.isLoading ? (
        <Spinner label="Loading algos…" />
      ) : query.isError ? (
        <Empty icon={Bot} title="Algo status unavailable">
          {query.error.message}
        </Empty>
      ) : (
        <div className="grid grid-cols-[minmax(0,1fr)] gap-3 sm:grid-cols-2 2xl:grid-cols-4">
          {algos.map((a) => (
            <AlgoCard
              key={a.key}
              algo={a}
              session={session}
              onOpen={setOpen}
              onBacktest={backtestable?.has(a.key) ? () => onBacktest(a.key) : null}
              onAction={act}
              busy={action.isPending && action.variables?.key === a.key}
              pending={a.running && signalled[a.key]?.pid === a.pid ? signalled[a.key].label : null}
            />
          ))}
        </div>
      )}
      {recorders.length > 0 && (
        <section className="mt-4" aria-label="Data recorders">
          <h3 className="mb-2 flex items-center gap-1.5 text-[11px] font-medium tracking-wide text-ink-3 uppercase">
            <Database size={12} /> Data recorders
            <span className="font-normal normal-case">: place no orders; a missed day can't be recorded later</span>
          </h3>
          <div className="flex flex-col gap-1.5">
            {recorders.map((r) => (
              <RecorderRow
                key={r.key}
                algo={r}
                onOpen={setOpen}
                onAction={act}
                busy={action.isPending && action.variables?.key === r.key}
                pending={r.running && signalled[r.key]?.pid === r.pid ? signalled[r.key].label : null}
              />
            ))}
          </div>
        </section>
      )}
      {confirm && (
        <ConfirmDialog
          open
          title={CONFIRM[confirm.action](confirm.algo, live).title}
          confirmLabel={CONFIRM[confirm.action](confirm.algo, live).label}
          tone={CONFIRM[confirm.action](confirm.algo, live).tone}
          loading={action.isPending}
          disabled={confirm.action === 'start' && !!confirm.algo.configurable_sessions && startSessions.length === 0}
          onClose={() => setConfirm(null)}
          onConfirm={() => {
            const { algo, action: kind } = confirm
            action.mutate(
              { key: algo.key, action: kind, sessions: kind === 'start' && algo.configurable_sessions ? startSessions : undefined },
              {
                onSuccess: (d) => {
                  toast('success', DONE[d.status]?.(algo, d) ?? `${algo.title}: ${d.status}`)
                  if (kind !== 'start' && d.status !== 'stopped') {
                    setSignalled((s) => ({ ...s, [algo.key]: { pid: d.pid, label: kind === 'flatten' ? 'Flattening…' : 'Stopping…' } }))
                  }
                },
                onError: (e) => toast('error', e.message),
                onSettled: () => setConfirm(null),
              },
            )
          }}
        >
          {CONFIRM[confirm.action](confirm.algo, live).body}
          {confirm.action === 'start' && <StageWarning algo={confirm.algo} />}
          {confirm.action === 'start' && confirm.algo.configurable_sessions && (
            <SessionPicker algo={confirm.algo} value={startSessions} onChange={setStartSessions} />
          )}
        </ConfirmDialog>
      )}
      {openAlgo && (
        <LogDrawer
          algo={openAlgo}
          onClose={() => setOpen(null)}
          onSelectSymbol={(s) => {
            onSelectSymbol(s)
            setOpen(null)
          }}
        />
      )}
    </Card>
  )
}
