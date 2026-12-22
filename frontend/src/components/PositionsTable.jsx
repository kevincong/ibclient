import { useState } from 'react'
import clsx from 'clsx'
import { Bot, Briefcase, ShieldAlert, ShieldCheck, ShieldHalf, X } from 'lucide-react'
import { useTradeAction } from '../lib/hooks'
import { money, pct, price, qty, tone } from '../lib/format'
import { Badge, Button, Card, ConfirmDialog, Empty, StaleNote, Unread } from './ui'
import { useToast } from '../lib/toast'

function Protection({ p }) {
  if (p.status === 'leg')
    return (
      <Badge tone="neutral" title="A market hedge for another position (see the Protect card)">
        <ShieldHalf size={12} /> Hedge leg
      </Badge>
    )
  if (p.status === 'hedged')
    return (
      <Badge tone="warn" title={`Market-hedged with ${p.hedgeEtf}: the market's share of the risk is offset, the loss is not capped`}>
        <ShieldHalf size={12} /> β-hedged {p.hedgeEtf}
      </Badge>
    )
  if (p.option && !p.level)
    return (
      <Badge
        tone={p.status === 'full' ? 'gain' : 'warn'}
        title={p.status === 'full' ? 'Long puts (or calls, for a short) cover the shares' : `Options cover ${qty(p.covered)} shares, not all of them`}
      >
        {p.status === 'full' ? <ShieldCheck size={12} /> : <ShieldHalf size={12} />} Options
      </Badge>
    )
  if (p.status === 'design')
    return (
      <Badge tone="neutral" title="The owning algo holds this without a broker stop by design: its exit rule is the risk control">
        No stop (by design)
      </Badge>
    )
  if (p.status === 'unknown')
    return (
      <Badge tone="warn" title="The open orders or the algos couldn't be read, so whether a stop covers this isn't known">
        Unknown
      </Badge>
    )
  if (p.status === 'none')
    return (
      <Badge tone="loss" title="No working stop or trailing stop on the exit side">
        <ShieldAlert size={12} /> None
      </Badge>
    )
  return (
    <div className="flex flex-col items-start gap-0.5">
      <Badge tone={p.status === 'full' ? 'gain' : 'warn'} title={p.status === 'partial' ? 'Stop covers only part of the position' : undefined}>
        {p.status === 'full' ? <ShieldCheck size={12} /> : <ShieldHalf size={12} />}
        {p.trailing ? 'Trail' : 'Stop'} {price(p.level)}
      </Badge>
      {p.distance != null && <span className="num text-[11px] text-ink-3">{pct(p.distance)} away</span>}
      {p.option && <span className="text-[11px] text-ink-3">+ options</span>}
    </div>
  )
}

export default function PositionsTable({ query, rows, netLiq, attribution, selected, onSelect }) {
  const toast = useToast()
  const [closing, setClosing] = useState(null)
  const close = useTradeAction((symbol) => ({ path: `/positions/close/${symbol}` }))
  const unprotected = rows.filter((r) => r.protection.status === 'none')
  const totals = rows.reduce(
    (t, r) => ({ value: t.value + (r.marketValue || 0), pnl: t.pnl + (r.unrealizedPNL || 0), risk: t.risk + (r.protection.riskToStop || 0) }),
    { value: 0, pnl: 0, risk: 0 },
  )

  const doClose = () =>
    close.mutate(closing.symbol, {
      onSuccess: () => toast('success', `Closing ${closing.symbol}`),
      onError: (e) => toast('error', e.message),
      onSettled: () => setClosing(null),
    })

  return (
    <Card title="Positions" icon={Briefcase} actions={rows.length ? <Badge>{rows.length}</Badge> : null} bodyClassName="overflow-x-auto">
      <StaleNote query={query} what="positions" />
      {unprotected.length > 0 && (
        <div className="flex items-center gap-2 border-b border-loss/30 bg-loss/10 px-4 py-2 text-xs text-loss">
          <ShieldAlert size={14} className="shrink-0" />
          <span>
            <b>{unprotected.map((r) => r.symbol).join(', ')}</b> {unprotected.length === 1 ? 'has' : 'have'} no protective stop or
            hedge: see the <b>Protect</b> card.
          </span>
        </div>
      )}
      {!query.data ? (
        <Unread query={query} icon={Briefcase} what="positions" />
      ) : rows.length === 0 ? (
        <Empty icon={Briefcase} title="No open positions">
          Positions opened manually or by the algos show up here with their protective stops.
        </Empty>
      ) : (
        <table className="w-full min-w-[760px] text-sm">
          <thead>
            <tr className="text-left text-[11px] tracking-wide text-ink-3 uppercase">
              {['Symbol', 'Qty', 'Avg', 'Last', 'Value', 'Unrealized', 'Weight', 'Protection', ''].map((h, i) => (
                <th key={h || i} className={clsx('px-3 py-2 font-medium', i > 0 && i < 7 && 'text-right')}>
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => {
              const pnlPct = r.avgCost && r.position ? r.unrealizedPNL / Math.abs(r.avgCost * r.position) : null
              const algo = attribution[r.symbol]
              return (
                <tr
                  key={r.symbol}
                  onClick={() => onSelect(r.symbol)}
                  className={clsx('cursor-pointer border-t border-line transition hover:bg-surface-2', r.symbol === selected && 'bg-accent/5')}
                >
                  <td className="px-3 py-2">
                    <div className="font-semibold">{r.symbol}</div>
                    <div className="flex items-center gap-1 text-[11px] text-ink-3">
                      {algo ? (
                        <>
                          <Bot size={11} className={algo.running ? 'text-accent' : undefined} /> {algo.title}
                        </>
                      ) : (
                        'Manual'
                      )}
                    </div>
                  </td>
                  <td className={clsx('num px-3 py-2 text-right font-medium', r.position > 0 ? 'text-long' : 'text-short')}>
                    {r.position > 0 ? '+' : ''}
                    {qty(r.position)}
                  </td>
                  <td className="num px-3 py-2 text-right text-ink-2">{price(r.avgCost)}</td>
                  <td className="num px-3 py-2 text-right">{price(r.marketPrice)}</td>
                  <td className="num px-3 py-2 text-right text-ink-2">{money(r.marketValue)}</td>
                  <td className={clsx('num px-3 py-2 text-right', tone(r.unrealizedPNL))}>
                    <div>{money(r.unrealizedPNL, { sign: true })}</div>
                    <div className="text-[11px] opacity-80">{pct(pnlPct, { sign: true })}</div>
                  </td>
                  <td className="num px-3 py-2 text-right text-ink-2">{netLiq ? pct(Math.abs(r.marketValue) / netLiq, { digits: 1 }) : '—'}</td>
                  <td className="px-3 py-2">
                    <Protection p={r.protection} />
                  </td>
                  <td className="px-3 py-2 text-right">
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={(e) => {
                        e.stopPropagation()
                        setClosing(r)
                      }}
                    >
                      <X size={13} /> Close
                    </Button>
                  </td>
                </tr>
              )
            })}
          </tbody>
          <tfoot>
            <tr className="border-t border-line text-xs text-ink-3">
              <td className="px-3 py-2 font-medium uppercase" colSpan={4}>
                Total
              </td>
              <td className="num px-3 py-2 text-right text-ink-2">{money(totals.value)}</td>
              <td className={clsx('num px-3 py-2 text-right', tone(totals.pnl))}>{money(totals.pnl, { sign: true })}</td>
              <td />
              <td className="num px-3 py-2" colSpan={2}>
                {money(totals.risk)} at risk to stops
              </td>
            </tr>
          </tfoot>
        </table>
      )}
      <ConfirmDialog
        open={!!closing}
        title={`Close ${closing?.symbol}?`}
        confirmLabel="Close position"
        loading={close.isPending}
        onConfirm={doClose}
        onClose={() => setClosing(null)}
      >
        Cancels {closing?.symbol}'s resting exit orders, then closes {qty(Math.abs(closing?.position ?? 0))} shares (market in regular
        hours, marketable limit otherwise).
        {attribution[closing?.symbol]?.running && (
          <p className="mt-2 text-warn">{attribution[closing.symbol].title} is running and may be managing this position.</p>
        )}
      </ConfirmDialog>
    </Card>
  )
}
