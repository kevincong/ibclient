import { useEffect, useState } from 'react'
import clsx from 'clsx'
import { Activity, Ban, Moon, OctagonX, Sun } from 'lucide-react'
import { useHealth, useTradeAction } from '../lib/hooks'
import { Badge, Button, ConfirmDialog } from './ui'
import { useToast } from '../lib/toast'

// s a held position may lack its portfolio row before the banner shows: a fill's row trails its
// position event by ~0.1 s; at 10 s the backend starts re-requesting the account updates
const PORTFOLIO_GAP_S = 10

// Flatten-all answers 200 with one row per position: the ones it didn't close (another client's
// order on it, a failed close, one opened while it ran) must not read as "sent".
const NOT_CLOSED = new Set(['Refused', 'Error', 'Residual'])
function flattenSummary(rows) {
  const left = (Array.isArray(rows) ? rows : []).filter((r) => NOT_CLOSED.has(r.status))
  if (!left.length) return null
  return `Flatten-all: ${left.length} not closed: ${left.map((r) => `${r.symbol} (${r.status})`).join(', ')}`
}

const SESSIONS = {
  RTH: { label: 'Regular hours', tone: 'gain' },
  EXT: { label: 'Extended hours', tone: 'warn' },
  OVERNIGHT: { label: 'Overnight', tone: 'accent' },
  CLOSED: { label: 'Market closed', tone: 'neutral' },
}

function useNyClock() {
  const [now, setNow] = useState(() => new Date())
  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), 1000)
    return () => clearInterval(t)
  }, [])
  return now.toLocaleTimeString('en-US', { timeZone: 'America/New_York', hour12: false })
}

function ThemeToggle() {
  const [theme, setTheme] = useState(() => document.documentElement.dataset.theme || 'dark')
  const toggle = () => {
    const next = theme === 'dark' ? 'light' : 'dark'
    document.documentElement.dataset.theme = next
    try {
      localStorage.setItem('theme', next)
    } catch {
      // storage unavailable: theme just won't persist
    }
    setTheme(next)
    window.dispatchEvent(new CustomEvent('themechange', { detail: next }))
  }
  return (
    <Button variant="ghost" size="sm" onClick={toggle} aria-label="Toggle theme" className="w-8 px-0">
      {theme === 'dark' ? <Sun size={16} /> : <Moon size={16} />}
    </Button>
  )
}

function Dot({ ok, label, warn = false, title }) {
  return (
    <span className="flex items-center gap-1.5 text-xs text-ink-2" title={title}>
      <span
        className={clsx(
          'size-2 rounded-full',
          !ok ? 'bg-loss animate-pulse' : warn ? 'bg-warn' : 'bg-gain',
        )}
      />
      {label}
    </span>
  )
}

// ib_async's own counts on the backend's IB session (/health ib_runtime): amber
// while it holds requests back to IB's pacing, or once a request timed out, was
// refused or failed since the connection began; the tooltip has the counts.
function ibRequestsStatus(rt) {
  if (!rt) return null
  const r = rt.requests ?? {}
  const problems = [
    rt.throttling && 'throttling now',
    r.timed_out > 0 && `${r.timed_out} timed out`,
    r.refused > 0 && `${r.refused} refused`,
    r.failed > 0 && `${r.failed} failed`,
    rt.streams_refused > 0 && `${rt.streams_refused} streams refused`,
  ].filter(Boolean)
  const codes = (o) =>
    Object.entries(o ?? {})
      .map(([c, n]) => `${c}×${n}`)
      .join(' ')
  const title = [
    `IB requests since ${rt.since ? new Date(rt.since).toLocaleTimeString('en-US', { timeZone: 'America/New_York', hour12: false }) : '?'} ET`,
    `opened ${r.opened ?? 0}, answered ${r.answered ?? 0}, waiting ${r.waiting ?? 0}`,
    ...(problems.length ? [problems.join(', ')] : []),
    `quote lines ${rt.streams?.market_data ?? 0}, depth ${rt.streams?.depth ?? 0}, tick-by-tick ${rt.streams?.tick_by_tick ?? 0}`,
    ...(Object.keys(rt.errors ?? {}).length ? [`errors ${codes(rt.errors)}`] : []),
    ...(Object.keys(rt.warnings ?? {}).length ? [`warnings ${codes(rt.warnings)}`] : []),
  ].join('\n')
  return { warn: problems.length > 0, title }
}

export default function TopBar() {
  const { data: health, isError } = useHealth()
  const clock = useNyClock()
  const toast = useToast()
  const [confirm, setConfirm] = useState(null) // 'cancel' | 'flatten'
  const cancelAll = useTradeAction(() => ({ path: '/orders/cancel-all' }))
  const flattenAll = useTradeAction(() => ({ path: '/positions/close-all' }))

  const live = health?.mode === 'live_trading'
  const session = SESSIONS[health?.session] ?? null
  // No link to IB is a different problem from a competing login: different banner.
  const ibRequests = ibRequestsStatus(health?.ib_runtime)
  const linkDown = ['tws', 'ib_server'].some((r) => health?.market_data?.blocked?.includes(r))

  const run = (mutation, okText, problems = () => null) =>
    mutation.mutate(undefined, {
      onSuccess: (data) => {
        const problem = problems(data)
        toast(problem ? 'error' : 'success', problem ?? okText)
      },
      onError: (e) => toast('error', e.message),
      onSettled: () => setConfirm(null),
    })

  return (
    <header className="sticky top-0 z-30 border-b border-line bg-page/85 backdrop-blur">
      <div className="mx-auto flex max-w-[1800px] flex-wrap items-center gap-x-5 gap-y-2 px-4 py-2.5">
        <div className="flex items-center gap-2">
          <div className="grid size-7 place-items-center rounded-lg bg-accent text-accent-ink">
            <Activity size={16} strokeWidth={2.5} />
          </div>
          <span className="font-semibold tracking-tight">IBKR Desk</span>
          {health && (
            <Badge tone={live ? 'loss' : 'accent'} className={clsx(live && 'animate-pulse')}>
              {live ? 'LIVE' : 'PAPER'}
            </Badge>
          )}
        </div>

        <div className="flex items-center gap-4">
          {isError ? (
            <Dot ok={false} label="Backend offline" />
          ) : (
            <>
              <Dot ok={!!health?.ib_connected} label="TWS" />
              <Dot ok={!!health?.ib_server_connected} label="IB servers" />
              {health?.market_data && <Dot ok={health.market_data.live} label="Live data" />}
              {ibRequests && (
                <Dot ok={!!health?.ib_connected} warn={ibRequests.warn} label="IB requests" title={ibRequests.title} />
              )}
            </>
          )}
        </div>

        <div className="flex items-center gap-2">
          {session && <Badge tone={session.tone}>{session.label}</Badge>}
          <span className="num text-xs text-ink-2">{clock} ET</span>
        </div>

        <div className="ml-auto flex items-center gap-1.5">
          <Button variant="ghost" size="sm" onClick={() => setConfirm('cancel')}>
            <Ban size={14} /> Cancel all orders
          </Button>
          <Button variant="danger" size="sm" onClick={() => setConfirm('flatten')}>
            <OctagonX size={14} /> Flatten all
          </Button>
          <ThemeToggle />
        </div>
      </div>

      {isError && (
        <div className="border-t border-loss/30 bg-loss/10 px-4 py-1.5 text-center text-xs text-loss">
          Can't reach the backend. Start it with <code className="num">./start.sh start</code>. Data shown may be stale.
        </div>
      )}
      {!isError && health?.market_data?.live === false && linkDown && (
        <div className="border-t border-loss/30 bg-loss/10 px-4 py-1.5 text-center text-xs text-loss" role="alert">
          <b>
            {health.market_data.blocked.includes('tws')
              ? 'The backend is not connected to TWS'
              : 'TWS has lost its connection to IB'}
          </b>
          {' — '}no live market data. Algos have paused new entries and software stops; broker-side stops stay at IB. The
          backend reconnects on its own once TWS is back.
          {health.connect_error && (
            <div className="mt-0.5">
              TWS refused the connection
              {health.connect_error.code != null && (
                <>
                  : <b>IB error {health.connect_error.code}</b>
                </>
              )}
              {' — '}
              {health.connect_error.hint ?? health.connect_error.message}
            </div>
          )}
        </div>
      )}
      {!isError && health?.market_data?.live === false && !linkDown && (
        <div className="border-t border-loss/30 bg-loss/10 px-4 py-1.5 text-center text-xs text-loss" role="alert">
          <b>Another session is logged in on your IBKR username</b>
          {health.market_data.competing_since &&
            ` (since ${new Date(health.market_data.competing_since).toLocaleTimeString('en-US', { timeZone: 'America/New_York', hour12: false })} ET)`}
          {' — '}
          {[
            health.market_data.blocked?.includes('quotes') && 'live prices are delayed/frozen',
            health.market_data.blocked?.includes('historical') && 'historical data and the scanner are blocked',
          ]
            .filter(Boolean)
            .join('; ') || 'market data is degraded'}
          . Algos have paused new entries and software stops. Log out of the IBKR mobile app (closing it isn't enough) or use a
          second username for it.
        </div>
      )}

      {!isError && health?.portfolio?.synced === false && health.portfolio.missing_s >= PORTFOLIO_GAP_S && (
        <div className="border-t border-loss/30 bg-loss/10 px-4 py-1.5 text-center text-xs text-loss" role="alert">
          <b>TWS holds {health.portfolio.missing.join(', ')} but hasn't sent their portfolio rows</b>
          {` (${Math.round(health.portfolio.missing_s)} s)`}
          {' — '}positions reads are refused, so algos keep their last snapshot and the positions table may be
          incomplete. The backend re-requests the account updates every minute; if this stays, restart the backend
          (<code className="num">./start.sh restart</code>) for a fresh IB session.
        </div>
      )}

      <ConfirmDialog
        open={confirm === 'cancel'}
        title="Cancel every open order?"
        confirmLabel="Cancel all orders"
        loading={cancelAll.isPending}
        onConfirm={() => run(cancelAll, 'Cancel-all sent')}
        onClose={() => setConfirm(null)}
      >
        This is the global kill switch: it cancels <b>all</b> working orders in the account, including
        the algos' protective stops. Positions stay open and unprotected.
      </ConfirmDialog>
      <ConfirmDialog
        open={confirm === 'flatten'}
        title="Flatten every position?"
        confirmLabel="Flatten all"
        loading={flattenAll.isPending}
        onConfirm={() => run(flattenAll, 'Flatten-all sent', flattenSummary)}
        onClose={() => setConfirm(null)}
      >
        Closes <b>every</b> position in the account, including ones running algos are managing. Each
        position's resting exit orders are cancelled first.
        {live && <p className="mt-2 font-semibold text-loss">This is the LIVE account.</p>}
      </ConfirmDialog>
    </header>
  )
}
