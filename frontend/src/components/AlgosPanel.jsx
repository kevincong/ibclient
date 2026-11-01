import { useEffect, useMemo, useRef, useState } from 'react'
import clsx from 'clsx'
import { Bot, Check, OctagonX, Play, ScrollText, Square, Terminal, X } from 'lucide-react'
import { useAlgoAction, useAlgoLog } from '../lib/hooks'
import { ago, money, tone } from '../lib/format'
import { useToast } from '../lib/toast'
import { Badge, Button, Card, ConfirmDialog, Empty, Segmented, Spinner } from './ui'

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

function AlgoCard({ algo, session, onOpen, onAction, pending, busy }) {
  const run = algo.last_run
  const inWindow = session && algo.sessions.includes(session)
  const c = run?.counts ?? {}
  return (
    <div className={clsx('flex flex-col gap-2.5 rounded-xl border bg-surface p-3.5', algo.running ? 'border-accent/40' : 'border-line')}>
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <h3 className="truncate text-sm font-semibold">{algo.title}</h3>
          <p className="text-[11px] text-ink-3">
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

      <div className="flex flex-wrap items-center gap-1">
        {algo.sessions.map((s) => (
          <span key={s} className={clsx('rounded px-1.5 py-0.5 text-[10px] font-semibold', s === session ? 'bg-accent/15 text-accent' : 'bg-surface-2 text-ink-3')}>
            {s}
          </span>
        ))}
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
            <Button size="sm" variant="danger" className="flex-1" disabled={busy || !!pending} onClick={() => onAction(algo, 'flatten')}>
              <OctagonX size={13} /> Stop &amp; flatten
            </Button>
          </>
        ) : (
          <>
            <Button size="sm" variant="primary" className="flex-1" disabled={busy} onClick={() => onAction(algo, 'start')}>
              <Play size={12} /> Start
            </Button>
            <CopyCommand script={algo.script} />
          </>
        )}
        <Button size="sm" variant="outline" disabled={!run} onClick={() => onOpen(algo)} aria-label={`${algo.title} log`}>
          <ScrollText size={13} /> Log
        </Button>
      </div>
    </div>
  )
}

function LogDrawer({ algo, onClose, onSelectSymbol }) {
  const { data, isLoading } = useAlgoLog(algo.key, algo.running)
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
        <div ref={scroller} className="min-h-0 flex-1 overflow-y-auto py-1">
          {isLoading ? (
            <Spinner label="Loading log…" />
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

const CONFIRM = {
  start: (a, live) => ({
    title: `Start ${a.title}?`,
    label: 'Start',
    tone: live ? 'danger' : 'primary',
    body: (
      <>
        Launches <code className="num">{a.script}</code> as a background process on this machine. It trades the{' '}
        <b className={live ? 'text-loss' : undefined}>{live ? 'LIVE' : 'paper'}</b> account during {a.sessions.join(' / ')} and keeps
        running until you stop it, even if the backend restarts.
      </>
    ),
  }),
  stop: (a) => ({
    title: `Stop ${a.title}?`,
    label: 'Stop',
    tone: 'primary',
    body: (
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
  started: (a, d) => `${a.title} started (pid ${d.pid})`,
  stopped: (a) => `${a.title} stopped`,
  stopping: (a) => `${a.title} is stopping…`,
  flattening: (a) => `${a.title} is closing its positions, then stopping`,
}

export default function AlgosPanel({ query, session, live, onSelectSymbol }) {
  const toast = useToast()
  const action = useAlgoAction()
  const [confirm, setConfirm] = useState(null) // { algo, action }
  // key -> { pid, label }: shown while that same process is still running.
  const [signalled, setSignalled] = useState({})
  const [open, setOpen] = useState(null)
  const algos = query.data ?? []
  const running = algos.filter((a) => a.running).length
  // Keep the drawer's algo fresh as the list polls.
  const openAlgo = open && (algos.find((a) => a.key === open.key) ?? open)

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
              onAction={(algo, kind) => setConfirm({ algo, action: kind })}
              busy={action.isPending && action.variables?.key === a.key}
              pending={a.running && signalled[a.key]?.pid === a.pid ? signalled[a.key].label : null}
            />
          ))}
        </div>
      )}
      {confirm && (
        <ConfirmDialog
          open
          title={CONFIRM[confirm.action](confirm.algo, live).title}
          confirmLabel={CONFIRM[confirm.action](confirm.algo, live).label}
          tone={CONFIRM[confirm.action](confirm.algo, live).tone}
          loading={action.isPending}
          onClose={() => setConfirm(null)}
          onConfirm={() => {
            const { algo, action: kind } = confirm
            action.mutate(
              { key: algo.key, action: kind },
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
