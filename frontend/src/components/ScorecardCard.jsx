import { useState } from 'react'
import clsx from 'clsx'
import { ClipboardCheck } from 'lucide-react'
import { useScorecard } from '../lib/hooks'
import { money, tone } from '../lib/format'
import { Badge, Card, Empty, Spinner } from './ui'

const th = 'px-3 py-2 font-medium whitespace-nowrap'
const td = 'px-3 py-2 whitespace-nowrap'
const CHECK = { OK: 'gain', OUTSIDE: 'loss', WAIT: 'neutral' }
// backtest/performance/reconcile.check's lines, by their start
const CHECK_NAME = [
  ['real net per trade', 'net/trade'],
  ['real trades per day', 'trades/day'],
  ['worst real trade', 'worst trade'],
  ['P&L sim', 'sim vs real'],
]
const checkName = (text) => CHECK_NAME.find(([start]) => text.startsWith(start))?.[1] ?? 'check'

/** A row's totals "so far": its current version's (backend/app/core/algo_versions.py), else all of them. */
const soFar = (r) => ({
  trades: r.version_trades ?? r.all_trades,
  net: r.version_net ?? r.all_net,
  fixed: r.version_net_fixed ?? r.all_net_fixed ?? r.all_net,
  tiered: r.version_net_tiered ?? r.all_net_tiered,
  fees: r.version_fees ?? r.all_fees,
})

/** Net per trade so far vs the expectation written down before the paper run. Both at Fixed
 * fees: the expectations were written under Fixed, so a plan change can't pass for an edge
 * change (backtest/performance/reconcile.round_trips). The tooltip has what IB charged and the net at
 * Tiered from each fill's liquidity: the live account's plan, whatever paper bills. */
function PerTrade({ row }) {
  const exp = row.expectation
  const s = soFar(row)
  if (!s.trades) return <span className="text-ink-3">—</span>
  const mean = s.fixed / s.trades
  const charged = s.net / s.trades
  const tiered = s.tiered != null ? s.tiered / s.trades : null
  const title = `at Fixed fees; as charged ${money(charged, { sign: true })}${
    tiered != null ? `; at Tiered ${money(tiered, { sign: true })}` : ''
  }`
  return (
    <span className="num" title={title}>
      <span className={tone(mean)}>{money(mean, { sign: true })}</span>
      {exp && <span className="text-ink-3"> vs {money(exp.net_per_trade, { sign: true })}</span>}
    </span>
  )
}

function Checks({ checks }) {
  if (!checks.length) return <span className="text-ink-3">—</span>
  return (
    <span className="flex flex-wrap gap-1">
      {checks.map((c) => (
        <Badge key={c.text} tone={CHECK[c.status] ?? 'neutral'} title={c.text}>
          {c.status === 'WAIT' ? 'wait' : c.status === 'OK' ? 'in range' : 'outside'}
          {' · '}
          {checkName(c.text)}
        </Badge>
      ))}
    </span>
  )
}

/** TWS shows another figure for the day: in the account's currency, with every trade and the open
 * positions' move. This says how the two fit together (backtest/performance/scorecard.account_today). */
export function TwsFigure({ account: a }) {
  const usd = (v) => money(v, { sign: true })
  return (
    <p className="border-t border-line px-3 py-2 text-[13px] text-ink-2">
      TWS showed <span className={clsx('num', tone(a.daily))}>{money(a.daily, { sign: true, currency: a.base })}</span> for the day at{' '}
      {a.at.slice(11, 16)}
      {a.later > 0 && ` (before ${a.later} later fill${a.later > 1 ? 's' : ''})`}
      {a.base !== 'USD' && `, ${usd(a.daily_usd)} in USD`}: closed trades {usd(a.closed_usd)} (test and manual ones too), the rest,
      mostly open positions, {usd(a.rest_usd)}.
    </p>
  )
}

/**
 * Every algo's real paper results after commissions, from the fills
 * `python -m backtest scorecard` saved after each close (IB keeps only today's),
 * against the expectation each algo was given before its paper run.
 */
export default function ScorecardCard({ titles = {} }) {
  const [day, setDay] = useState(null)
  const query = useScorecard(day)
  const data = query.data
  const rows = (data?.rows ?? []).filter((r) => r.all_trades || r.trades || r.open.length)
  const sum = (k) => rows.reduce((a, r) => a + (r[k] || 0), 0)
  const total = (k) => rows.reduce((a, r) => a + (soFar(r)[k] || 0), 0)
  const outside = rows.filter((r) => r.checks.some((c) => c.status === 'OUTSIDE')).map((r) => titles[r.algo] ?? r.algo)

  return (
    <Card
      title="Paper scorecard"
      icon={ClipboardCheck}
      actions={
        data?.days?.length > 0 && (
          <label className="flex items-center gap-2 text-[11px] text-ink-3">
            Day
            <select
              value={data.day}
              onChange={(e) => setDay(e.target.value === data.days.at(-1) ? null : e.target.value)}
              className="num rounded-md border border-line bg-surface-2 px-2 py-1 text-[12px] text-ink"
            >
              {[...data.days].reverse().map((d) => (
                <option key={d} value={d}>
                  {d}
                </option>
              ))}
            </select>
          </label>
        )
      }
      bodyClassName="overflow-x-auto"
    >
      {query.isLoading ? (
        <Spinner label="Loading scorecard" />
      ) : query.isError ? (
        <Empty icon={ClipboardCheck} title="Scorecard unavailable">
          {query.error.message}
        </Empty>
      ) : !rows.length ? (
        <Empty icon={ClipboardCheck} title="No saved paper fills yet">
          Fills are saved after the close by <code>python -m backtest scorecard</code>; IB keeps only today's.
        </Empty>
      ) : (
        <>
          <table className="w-full min-w-[760px] text-sm">
            <thead>
              <tr className="text-left text-[11px] tracking-wide text-ink-3 uppercase">
                <th className={th}>Algo</th>
                <th className={clsx(th, 'text-right')}>Day trades</th>
                <th className={clsx(th, 'text-right')}>Day net</th>
                <th className={clsx(th, 'text-right')}>Trades so far</th>
                <th className={clsx(th, 'text-right')}>Net so far</th>
                <th className={clsx(th, 'text-right')}>Fees so far</th>
                <th className={clsx(th, 'text-right')}>Net / trade vs expected</th>
                <th className={clsx(th, 'text-right')}>Open lots</th>
                <th className={th}>Checks</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.algo} className="border-t border-line">
                  <td className={clsx(td, 'font-medium text-ink')}>
                    {titles[r.algo] ?? r.algo}
                    {r.version != null && (
                      <span
                        className="ml-1.5 text-[11px] font-normal text-ink-3"
                        title={`Version ${r.version}${r.version_since && `, since ${r.version_since}: ${r.version_what}`}${
                          r.all_trades > r.version_trades
                            ? `. Older versions, not counted: ${r.all_trades - r.version_trades} trades, ${money(r.all_net - r.version_net, { sign: true })}`
                            : ''
                        }`}
                      >
                        v{r.version}
                      </span>
                    )}
                    {r.by_hand > 0 && (
                      <span className="ml-1.5 text-[11px] font-normal text-ink-3" title="closed by hand, counted in the totals">
                        {r.by_hand} by hand
                      </span>
                    )}
                    {r.excluded > 0 && (
                      <span
                        className="ml-1.5 text-[11px] font-normal text-ink-3"
                        title="fills of end-to-end tests (executions/excluded.json), left out of every total"
                      >
                        {r.excluded} test fills left out
                      </span>
                    )}
                    {r.dropped?.length > 0 && (
                      <span
                        className="ml-1.5 text-[11px] font-normal text-warn"
                        title={`Lots open when a day's fills were saved before its after-hours close; their closing fills are lost: ${r.dropped
                          .map((d) => `${d.symbol} ${d.shares > 0 ? '+' : ''}${d.shares} (${d.day})`)
                          .join(', ')}`}
                      >
                        {r.dropped.length} lot(s) dropped
                      </span>
                    )}
                  </td>
                  <td className={clsx(td, 'num text-right')}>{r.trades}</td>
                  <td className={clsx(td, 'num text-right', tone(r.net))}>{r.trades ? money(r.net, { sign: true }) : '—'}</td>
                  <td className={clsx(td, 'num text-right')}>{soFar(r).trades}</td>
                  <td className={clsx(td, 'num text-right', tone(soFar(r).net))}>{money(soFar(r).net, { sign: true })}</td>
                  <td className={clsx(td, 'num text-right text-ink-2')}>{money(soFar(r).fees)}</td>
                  <td className={clsx(td, 'text-right')}>
                    <PerTrade row={r} />
                  </td>
                  <td className={clsx(td, 'num text-right')} title={r.open.map((o) => `${o.side} ${o.shares} ${o.symbol} @ ${o.entry_price}`).join('\n')}>
                    {r.open.length || '—'}
                  </td>
                  <td className={td}>
                    <Checks checks={r.checks} />
                  </td>
                </tr>
              ))}
              <tr className="border-t border-line font-medium">
                <td className={td}>Total</td>
                <td className={clsx(td, 'num text-right')}>{sum('trades')}</td>
                <td className={clsx(td, 'num text-right', tone(sum('net')))}>{money(sum('net'), { sign: true })}</td>
                <td className={clsx(td, 'num text-right')}>{total('trades')}</td>
                <td className={clsx(td, 'num text-right', tone(total('net')))}>{money(total('net'), { sign: true })}</td>
                <td className={clsx(td, 'num text-right text-ink-2')}>{money(total('fees'))}</td>
                <td colSpan={3} />
              </tr>
            </tbody>
          </table>
          {data.account && <TwsFigure account={data.account} />}
          <p className="border-t border-line px-3 py-2 text-[11px] text-ink-3">
            USD after commissions, {data.upto.length} saved day(s) to {data.day}. Saved after each close by{' '}
            <code>python -m backtest scorecard</code> (IB keeps only today's fills), so today appears after that runs. "So far" counts each algo's current version only
            {sum('all_trades') > total('trades') &&
              ` (older versions: ${sum('all_trades') - total('trades')} trades, ${money(sum('all_net') - total('net'), { sign: true })})`}
            .
            {outside.length > 0 && <span className="ml-1 text-loss">Outside its expectation: {outside.join(', ')}.</span>}
          </p>
        </>
      )}
    </Card>
  )
}
