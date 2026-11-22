import { useState } from 'react'
import clsx from 'clsx'
import { Scale, ShieldAlert, ShieldCheck, Umbrella } from 'lucide-react'
import { useHealth, useOptionPreview, useTradeAction } from '../lib/hooks'
import { expiryLabel, money, pct, price, qty } from '../lib/format'
import { useToast } from '../lib/toast'
import { Badge, Button, Card, ConfirmDialog, Spinner } from './ui'

const WEAK_HEDGE = 0.3 // a market hedge that removes less of the variance than this is flagged

// The backend's numbers come from daily bars (cached 10 min); the levels and
// sizes are redone here at the position's live price.
const tick = (v) => (v >= 1 ? Math.round(v * 100) / 100 : Math.round(v * 10000) / 10000)
const commission = (shares) => Math.max(1, 0.005 * Math.abs(shares))

/**
 * Shown only while a manual stock position has nothing protecting it: no
 * working stop / trail for (all of) its shares, no long put or call on it,
 * no market hedge. One section per such position, with the ways to protect
 * it priced: a stop 2 x ATR away, options (100+ shares: a protective put or
 * collar on a long, a protective call on a short; one contract per 100, the
 * rest left to a stop), or a market hedge in VOO / QQQM sized by beta. Every choice opens a
 * confirmation with the exact order; nothing is placed without it.
 */
export default function ProtectCard({ candidates, hedgeHoldings = {}, live }) {
  if (!candidates.length) return null
  return (
    <Card
      title="Protect"
      icon={ShieldAlert}
      actions={<Badge tone="loss">{candidates.length} to protect</Badge>}
      className="border-loss/40"
      bodyClassName="flex flex-col divide-y divide-line"
    >
      {candidates.map((c) => (
        <Position key={c.row.symbol} {...c} hedgeHoldings={hedgeHoldings} live={live} />
      ))}
    </Card>
  )
}

function Position({ row, hedge, hedgeHoldings, live }) {
  const long = row.position > 0
  const size = Math.abs(row.position)
  const open = Math.max(0, size - (row.protection.covered || 0)) // shares nothing covers yet
  const signed = long ? open : -open
  const data = hedge?.data
  const px = row.marketPrice || data?.price
  const [order, setOrder] = useState(null) // {title, lines, request}

  return (
    <div className="flex flex-col gap-3 p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <div className="text-sm">
          <b>{row.symbol}</b>{' '}
          <span className={clsx('num font-medium', long ? 'text-long' : 'text-short')}>
            {long ? '+' : ''}
            {qty(row.position)}
          </span>{' '}
          <span className="num text-ink-3">@ {price(row.marketPrice)}</span>
          {open < size && <span className="ml-2 text-xs text-warn">{qty(size - open)} already covered: protecting the other {qty(open)}</span>}
        </div>
        {data?.var95 != null && (
          <span className="text-xs text-ink-3" title="One-day loss exceeded on 1 day in 20, from the last year's daily volatility">
            1-day 95% risk <b className="num text-ink-2">{money((data.var95 * open * px) / (size * data.price))}</b> · vol {pct(data.vol, { digits: 0 })}/y
          </span>
        )}
      </div>
      {hedge?.isLoading ? (
        <Spinner label="Working out hedges" />
      ) : hedge?.isError ? (
        <p className="text-xs text-loss">Couldn't price hedges: {hedge.error.message}</p>
      ) : (
        <div className="grid gap-3 md:grid-cols-3">
          <StopChoice data={data} row={row} px={px} open={open} onPick={setOrder} />
          <OptionChoice row={row} open={open} long={long} onPick={setOrder} />
          <BetaChoice data={data} px={px} signed={signed} held={hedgeHoldings} onPick={setOrder} />
        </div>
      )}
      <PlaceDialog order={order} live={live} onClose={() => setOrder(null)} />
    </div>
  )
}

function Choice({ icon: Icon, title, badge, children, action }) {
  return (
    <div className="flex flex-col gap-2 rounded-lg border border-line bg-surface-2/50 p-3">
      <div className="flex items-center justify-between gap-2">
        <span className="flex items-center gap-1.5 text-sm font-semibold">
          <Icon size={14} /> {title}
        </span>
        {badge}
      </div>
      <div className="flex-1 text-xs text-ink-2">{children}</div>
      {action}
    </div>
  )
}

function StopChoice({ data, row, px, open, onPick }) {
  const b = data?.stop
  if (!b || !px) return <Choice icon={ShieldCheck} title="Stop">No daily history to size a stop.</Choice>
  const long = row.position > 0
  const level = tick(long ? px - b.multiple * b.atr : px + b.multiple * b.atr)
  const s = { ...b, price: level, distance_pct: Math.abs(px - level) / px }
  const maxLoss = Math.abs(px - level) * open + commission(open)
  return (
    <Choice
      icon={ShieldCheck}
      title="Stop"
      badge={<Badge tone="gain">Recommended</Badge>}
      action={
        <Button
          size="sm"
          variant="primary"
          onClick={() =>
            onPick({
              title: `${s.action} stop ${qty(open)} ${row.symbol} @ ${price(s.price)}`,
              lines: [
                `${s.action} ${qty(open)} ${row.symbol}, stop ${price(s.price)}, good till cancelled, regular hours.`,
                `Max loss about ${money(maxLoss)} if it fills at the stop (a gap can fill it lower).`,
              ],
              request: {
                path: '/orders/stop',
                body: { symbol: row.symbol, action: s.action, quantity: open, stop_price: s.price, tif: 'GTC', outside_rth: false },
              },
            })
          }
        >
          Place stop
        </Button>
      }
    >
      <div>
        Stop at <b className="num">{price(s.price)}</b> ({pct(s.distance_pct)} away, {s.method}: about two days' range).
      </div>
      <div className="mt-1">
        Caps the loss at about <b className="num">{money(maxLoss)}</b>. Costs nothing unless it fills.
      </div>
    </Choice>
  )
}

function OptionChoice({ row, open, long, onPick }) {
  const preview = useOptionPreview()
  const contracts = Math.floor(open / 100) // one contract insures 100 shares
  const covered = contracts * 100
  const rest = open - covered
  const title = long ? 'Put or collar' : 'Protective call'
  if (contracts < 1)
    return (
      <Choice icon={Umbrella} title={title}>
        Needs 100+ unprotected shares (one contract each 100); this is {qty(open)}.
      </Choice>
    )
  const price_ = (strategy) => preview.mutate({ path: '/options/strategy/preview', body: { symbol: row.symbol, strategy, quantity: contracts } })
  const pending = (strategy) => preview.isPending && preview.variables?.body.strategy === strategy
  // A preview of another position's strategy (the hook is per card section,
  // but guard anyway) or of the other side is ignored.
  const d = preview.data?.symbol === row.symbol ? preview.data : null
  const net = d?.net_mid
  const cost = net != null ? net * d.multiplier * d.quantity : null
  const maxLoss = d?.risk ? (d.risk.max_loss_total ?? (d.risk.max_loss != null ? d.risk.max_loss * d.quantity : null)) : null
  const restNote = rest > 0 ? `Covers ${qty(covered)} of the ${qty(open)} shares; the other ${qty(rest)} stay exposed (use a stop for them once this fills).` : null
  const what = d?.strategy === 'collar' ? 'collar' : d?.strategy === 'protective_call' ? 'call' : 'put'
  const pick = () =>
    onPick({
      title: `${d.title} on ${row.symbol}`,
      lines: [
        ...d.legs.map((l) => `${l.action} ${d.quantity * l.ratio} ${row.symbol} ${expiryLabel(l.expiry)} ${l.strike} ${l.right === 'P' ? 'put' : 'call'}`),
        `${d.legs.length > 1 ? 'One combo limit' : 'Limit'} at ${net > 0 ? 'a debit' : 'a credit'} of ${price(Math.abs(net))} a share (${money(Math.abs(cost))}), day order.`,
        ...(maxLoss != null ? [`Shares + options: max loss ${money(Math.abs(maxLoss))} at expiry, on ${qty(covered)} shares.`] : []),
        ...(restNote ? [restNote] : []),
      ],
      request: {
        path: '/options/order',
        body: {
          symbol: row.symbol,
          legs: d.legs.map(({ expiry, strike, right, action, ratio }) => ({ expiry, strike, right, action, ratio })),
          quantity: d.quantity,
          limit_price: Math.round(net * 100) / 100,
          tif: 'DAY',
        },
      },
    })
  return (
    <Choice
      icon={Umbrella}
      title={title}
      action={
        <div className="flex flex-wrap gap-2">
          {long ? (
            <>
              <Button size="sm" loading={pending('protective_put')} onClick={() => price_('protective_put')}>
                Price put
              </Button>
              <Button size="sm" loading={pending('collar')} onClick={() => price_('collar')}>
                Price collar
              </Button>
            </>
          ) : (
            <Button size="sm" loading={pending('protective_call')} onClick={() => price_('protective_call')}>
              Price call
            </Button>
          )}
          {d && (
            <Button size="sm" variant="primary" disabled={net == null || net === 0} onClick={pick}>
              Buy {what}
            </Button>
          )}
        </div>
      }
    >
      {preview.isError ? (
        <span className="text-loss">{preview.error.message}</span>
      ) : d ? (
        <>
          <div>
            {d.legs.map((l) => `${l.action === 'BUY' ? 'Buy' : 'Sell'} ${l.strike} ${l.right === 'P' ? 'put' : 'call'}`).join(', ')} ·{' '}
            {expiryLabel(d.legs[0].expiry)} · {d.quantity} contract{d.quantity > 1 ? 's' : ''}
          </div>
          <div className="mt-1">
            {cost != null ? (
              <>
                {cost >= 0 ? 'Costs' : 'Pays'} <b className="num">{money(Math.abs(cost))}</b>
              </>
            ) : (
              <span className="text-warn">No two-sided quote now</span>
            )}
            {maxLoss != null && (
              <>
                {' '}
                · max loss with shares <b className="num">{money(Math.abs(maxLoss))}</b>
              </>
            )}
          </div>
          {d.warnings?.filter((w) => !w.includes('assumes')).slice(0, 2).map((w) => (
            <div key={w} className="mt-1 text-warn">
              {w}
            </div>
          ))}
        </>
      ) : long ? (
        <div>
          Caps the loss below the put's strike until expiry; no gap risk. A put costs premium; a collar sells a call to pay for it and caps the upside.
        </div>
      ) : (
        <div>Caps the loss above the call's strike until expiry, gaps included (a stop can't). Costs the premium.</div>
      )}
      {restNote && <div className="mt-1 text-warn">{restNote}</div>}
    </Choice>
  )
}

function BetaChoice({ data, px, signed, held, onPick }) {
  const session = useHealth().data?.session
  const sized = (data?.hedges ?? []).filter((h) => h.shares)
  // IB nets an account's shares: a hedge in the opposite direction to a
  // VOO / QQQM position already held would offset it (undoing another
  // position's hedge), so such an ETF is skipped.
  const blocked = sized.filter((h) => held[h.etf] && Math.sign(held[h.etf]) !== Math.sign(h.shares))
  const options = sized.filter((h) => !blocked.includes(h)).sort((a, b) => b.corr - a.corr)
  const h = options[0]
  if (!h)
    return (
      <Choice icon={Scale} title="Market hedge">
        {blocked.length
          ? `Would offset the ${blocked.map((b) => `${qty(held[b.etf])} ${b.etf}`).join(' / ')} you hold as another hedge (IB nets shares). Use a stop.`
          : data?.hedges?.some((x) => x.error)
            ? data.hedges.find((x) => x.error).error
            : 'Too small, or too unrelated to the index, to hedge with whole ETF shares.'}
      </Choice>
    )
  const shares = -Math.round((h.beta * signed * px) / h.etf_price)
  const weak = h.variance_cut < WEAK_HEDGE
  const rth = session === 'RTH'
  const action = shares < 0 ? 'SELL' : 'BUY'
  return (
    <Choice
      icon={Scale}
      title="Market hedge"
      badge={weak ? <Badge tone="warn">Weak</Badge> : null}
      action={
        <Button
          size="sm"
          disabled={!rth || shares === 0}
          title={rth ? undefined : 'Market orders only in regular hours'}
          onClick={() =>
            onPick({
              title: `${action} ${qty(Math.abs(shares))} ${h.etf} (market hedge)`,
              lines: [
                `${action} ${qty(Math.abs(shares))} ${h.etf} at market, about ${money(Math.abs(shares) * h.etf_price)}.`,
                `Cuts about ${pct(h.variance_cut, { digits: 0 })} of the position's daily variance; the loss is not capped.`,
                'Close the hedge when you close the position.',
              ],
              request: { path: '/orders/market', body: { symbol: h.etf, action, quantity: Math.abs(shares) } },
            })
          }
        >
          {rth ? 'Place hedge' : 'Regular hours only'}
        </Button>
      }
    >
      <div>
        {action === 'SELL' ? 'Short' : 'Buy'} <b className="num">{qty(Math.abs(shares))}</b> {h.etf} ({money(Math.abs(shares) * h.etf_price)}) ·
        beta {h.beta.toFixed(2)}, correlation {h.corr.toFixed(2)}
      </div>
      <div className="mt-1">
        Removes <b className="num">{pct(h.variance_cut, { digits: 0 })}</b> of the daily variance: the market's share, not the stock's own. Loss not
        capped. ~{money(2 * commission(shares))} in commissions.
      </div>
      {blocked.length > 0 && (
        <div className="mt-1 text-ink-3">
          Not {blocked.map((b) => b.etf).join(' / ')}: you hold {blocked.map((b) => `${qty(held[b.etf])} ${b.etf}`).join(' / ')} as another hedge, and
          IB would net them.
        </div>
      )}
      {weak && <div className="mt-1 text-warn">Mostly the stock's own risk: a stop or put protects more.</div>}
    </Choice>
  )
}

function PlaceDialog({ order, live, onClose }) {
  const toast = useToast()
  const place = useTradeAction(({ path, body }) => ({ path, body }))
  return (
    <ConfirmDialog
      open={!!order}
      title={order?.title}
      tone={live ? 'danger' : 'primary'}
      confirmLabel={live ? 'Place on LIVE account' : 'Place order'}
      loading={place.isPending}
      onConfirm={() =>
        place.mutate(order.request, {
          onSuccess: (r) => toast('success', `${order.title} sent${r?.orderId ? ` (#${r.orderId})` : ''}`),
          onError: (e) => toast('error', e.message),
          onSettled: onClose,
        })
      }
      onClose={onClose}
    >
      {order?.lines.map((l) => (
        <p key={l} className="mt-1 first:mt-0">
          {l}
        </p>
      ))}
    </ConfirmDialog>
  )
}
