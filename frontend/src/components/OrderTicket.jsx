import { useState } from 'react'
import clsx from 'clsx'
import { AlertTriangle, ShieldCheck, Ticket, Zap } from 'lucide-react'
import { useHealth, useQuote, useTradeAction } from '../lib/hooks'
import { money, pct, price } from '../lib/format'
import { Badge, Button, Card, ConfirmDialog, Field, Segmented, inputClass } from './ui'
import { useToast } from '../lib/toast'

// Same spread gate the algos use (MAX_SPREAD_PCT): wider books eat the edge.
const MAX_SPREAD = 0.004

const TYPES = [
  { value: 'market', label: 'Market' },
  { value: 'limit', label: 'Limit' },
  { value: 'bracket', label: 'Bracket' },
  { value: 'stop', label: 'Stop' },
  { value: 'trail', label: 'Trail' },
]

// Time in force follows the market session unless the user picks one.
// "Overnight" is IBKR's Overnight TIF (TWS / Client Portal): in the API it is
// TIF DAY routed to the OVERNIGHT venue (20:00-03:50 ET), which accepts DAY
// only, so it's offered for limit orders during the overnight session.
// Outside that session a DAY order with outside-RTH works pre/after-hours.
const tifsFor = (type, session) =>
  type === 'limit' && session === 'OVERNIGHT'
    ? [
        { value: 'OVERNIGHT', label: 'Overnight (now)' },
        { value: 'DAY', label: 'DAY (from 4:00)' },
        { value: 'GTC', label: 'GTC (from 4:00)' },
      ]
    : [
        { value: 'DAY', label: 'DAY' },
        { value: 'GTC', label: 'GTC' },
      ]
const autoTif = (type, session) => (type === 'limit' && session === 'OVERNIGHT' ? 'OVERNIGHT' : 'DAY')
// Pre/after-hours (and overnight, for orders that wait for 4:00) need
// outside-RTH to work before the open or after the close.
const autoOutsideRth = (session) => session === 'EXT' || session === 'OVERNIGHT'

const num = (v) => {
  const n = parseFloat(v)
  return Number.isFinite(n) ? n : null
}

function QuoteBar({ quote, isError, onPick }) {
  const q = quote ?? {}
  const wide = q.spread_pct != null && q.spread_pct > MAX_SPREAD
  const stale = q.live === false
  const noData = q.data_type === 'none'
  const cell = (label, v, side) => (
    <button
      type="button"
      onClick={() => v && onPick(v, side)}
      className="flex flex-col items-start rounded-lg px-2 py-1 transition hover:bg-surface-3"
      title={v ? `Use ${label.toLowerCase()} as price` : undefined}
    >
      <span className="text-[10px] font-medium text-ink-3 uppercase">{label}</span>
      <span className={clsx('num text-sm font-semibold', side === 'BUY' ? 'text-long' : side === 'SELL' ? 'text-short' : 'text-ink')}>
        {price(v)}
      </span>
    </button>
  )
  return (
    <div className="flex items-center justify-between rounded-lg bg-surface-2 px-1 py-0.5">
      {cell('Bid', q.bid, 'SELL')}
      {cell('Last', q.last)}
      {cell('Ask', q.ask, 'BUY')}
      <div className="flex flex-col items-end px-2">
        <span className="text-[10px] font-medium text-ink-3 uppercase">
          {stale ? (
            <span
              className="rounded bg-warn/15 px-1 text-warn"
              title={noData ? 'IB sent no quote for this symbol' : 'Not a live quote: prices may be delayed or frozen'}
            >
              {noData ? 'no data' : q.data_type === 'live' ? 'stale' : q.data_type}
            </span>
          ) : (
            'Spread'
          )}
        </span>
        {isError ? (
          <span className="text-xs text-ink-3">no quote</span>
        ) : (
          <span className={clsx('num text-sm font-semibold', wide ? 'text-warn' : 'text-ink-2')} title={wide ? 'Wider than the 0.40% the algos will pay' : undefined}>
            {q.spread_pct != null ? pct(q.spread_pct) : '—'}
          </span>
        )}
      </div>
    </div>
  )
}

export default function OrderTicket({ symbol, position, netLiq, live }) {
  const toast = useToast()
  const { data: quote, isError: quoteError } = useQuote(symbol)
  const [side, setSide] = useState('BUY')
  const [type, setType] = useState('limit')
  const [qty, setQty] = useState('')
  const [limit, setLimit] = useState('')
  const [stop, setStop] = useState('')
  const [target, setTarget] = useState('')
  const [trail, setTrail] = useState('1.5')
  const [risk, setRisk] = useState('25')
  // null = automatic (follows the session) until the user picks a value.
  const [tif, setTif] = useState(null)
  const [outsideRth, setOutsideRth] = useState(null)
  const [confirming, setConfirming] = useState(false)
  const [confirmQuick, setConfirmQuick] = useState(null) // 'BUY' | 'SELL' on live

  const place = useTradeAction(({ path, body }) => ({ path, body }))
  const quick = useTradeAction((action) => ({ path: '/orders/quick', body: { symbol, action } }))

  // A TIF the current order type/session doesn't offer falls back to the session default.
  const session = useHealth().data?.session
  const tifOptions = tifsFor(type, session)
  const effTif = tif && tifOptions.some((t) => t.value === tif) ? tif : autoTif(type, session)
  const effOutsideRth = outsideRth ?? autoOutsideRth(session)
  const overnight = type === 'limit' && effTif === 'OVERNIGHT'

  const touch = side === 'BUY' ? quote?.ask : quote?.bid
  const entry = type === 'limit' || type === 'bracket' ? num(limit) : touch || quote?.last
  const q = parseInt(qty, 10) || 0
  const stopN = num(stop)
  const targetN = num(target)
  const perShareRisk = type === 'bracket' && entry && stopN ? Math.abs(entry - stopN) : null
  const rr = perShareRisk && targetN && entry ? Math.abs(targetN - entry) / perShareRisk : null
  const notional = entry && q ? entry * q : null
  const wide = quote?.spread_pct != null && quote.spread_pct > MAX_SPREAD

  const problems = []
  if (q <= 0) problems.push('Enter a quantity')
  if ((type === 'limit' || type === 'bracket') && !num(limit)) problems.push('Enter a limit price')
  if ((type === 'stop' || type === 'bracket') && !stopN) problems.push('Enter a stop price')
  if (type === 'trail' && !(num(trail) > 0)) problems.push('Enter a trail %')
  if (type === 'bracket' && entry && stopN) {
    const buy = side === 'BUY'
    if (buy ? stopN >= entry : stopN <= entry) problems.push(`Stop must be ${buy ? 'below' : 'above'} the entry`)
    if (targetN && (buy ? targetN <= entry : targetN >= entry)) problems.push(`Target must be ${buy ? 'above' : 'below'} the entry`)
  }

  const sizeByRisk = () => {
    const r = num(risk)
    if (r && perShareRisk) setQty(String(Math.max(1, Math.floor(r / perShareRisk))))
  }

  const protect = () => {
    if (!position) return
    setSide(position.position > 0 ? 'SELL' : 'BUY')
    setQty(String(Math.abs(position.position)))
    setType('stop')
    setTif('GTC')
    const px = position.marketPrice
    if (px) setStop((position.position > 0 ? px * 0.98 : px * 1.02).toFixed(2))
  }

  const request = () => {
    const base = { symbol, action: side, quantity: q }
    const ext = { tif: effTif, outside_rth: effOutsideRth }
    switch (type) {
      case 'market':
        return { path: '/orders/market', body: base }
      case 'limit':
        if (overnight) {
          const body = { ...base, tif: 'DAY', exchange: 'OVERNIGHT', limit_price: num(limit) }
          return { path: '/orders/limit', body }
        }
        return { path: '/orders/limit', body: { ...base, ...ext, limit_price: num(limit) } }
      case 'stop':
        return { path: '/orders/stop', body: { ...base, ...ext, stop_price: stopN } }
      case 'trail':
        return { path: '/orders/trailing-stop', body: { ...base, ...ext, trailing_percent: num(trail) } }
      default:
        return {
          path: '/orders/bracket',
          body: { ...base, ...ext, limit_price: num(limit), stop_loss_price: stopN, ...(targetN ? { take_profit_price: targetN } : {}) },
        }
    }
  }

  const send = () =>
    place.mutate(request(), {
      onSuccess: (data) => {
        const id = data?.orderId ?? data?.parent?.orderId
        toast('success', `${side} ${q} ${symbol} ${type} sent${id ? ` (#${id})` : ''}`)
        setConfirming(false)
      },
      onError: (e) => {
        toast('error', e.message)
        setConfirming(false)
      },
    })

  const submit = (e) => {
    e.preventDefault()
    if (problems.length) return
    if (live) setConfirming(true)
    else send()
  }

  const sendQuick = (action) =>
    quick.mutate(action, {
      onSuccess: (d) => toast('success', `Quick ${action} ${symbol}: ${d?.orders?.[0]?.type ?? d?.status ?? 'sent'}`),
      onError: (e) => toast('error', e.message),
      onSettled: () => setConfirmQuick(null),
    })
  const quickOrder = (action) => (live ? setConfirmQuick(action) : sendQuick(action))

  return (
    <Card
      title="Order ticket"
      icon={Ticket}
      actions={<span className="text-sm font-bold tracking-tight text-ink">{symbol}</span>}
      bodyClassName="overflow-y-auto"
    >
      <form onSubmit={submit} className="flex flex-col gap-3 p-3.5">
        <QuoteBar
          quote={quote}
          isError={quoteError}
          onPick={(v) => {
            setLimit(String(v))
            if (type === 'market') setType('limit')
          }}
        />

        {position && (
          <div className="flex items-center justify-between rounded-lg border border-line px-3 py-2 text-xs">
            <span className="text-ink-2">
              Holding{' '}
              <b className={clsx('num', position.position > 0 ? 'text-long' : 'text-short')}>
                {position.position > 0 ? '+' : ''}
                {position.position}
              </b>{' '}
              @ <span className="num">{price(position.avgCost)}</span>
            </span>
            <Button type="button" size="sm" variant="ghost" onClick={protect}>
              <ShieldCheck size={13} /> Protect
            </Button>
          </div>
        )}

        <Segmented
          value={side}
          onChange={setSide}
          className="grid grid-cols-2"
          options={[
            { value: 'BUY', label: 'Buy', activeClass: 'bg-long text-white' },
            { value: 'SELL', label: 'Sell', activeClass: 'bg-short text-white' },
          ]}
        />
        <Segmented value={type} onChange={setType} options={TYPES} className="grid grid-cols-5" />

        <div className="grid grid-cols-2 gap-2.5">
          <Field label="Quantity" hint={notional ? money(notional, { compact: true }) : null}>
            <input className={inputClass} type="number" min="1" step="1" value={qty} onChange={(e) => setQty(e.target.value)} placeholder="0" />
          </Field>

          {(type === 'limit' || type === 'bracket') && (
            <Field label={type === 'bracket' ? 'Entry limit' : 'Limit'}>
              <input className={inputClass} type="number" step="0.01" min="0" value={limit} onChange={(e) => setLimit(e.target.value)} placeholder={price(touch)} />
            </Field>
          )}
          {(type === 'stop' || type === 'bracket') && (
            <Field label="Stop" hint={entry && stopN ? pct(Math.abs(entry - stopN) / entry) : null}>
              <input className={inputClass} type="number" step="0.01" min="0" value={stop} onChange={(e) => setStop(e.target.value)} />
            </Field>
          )}
          {type === 'bracket' && (
            <Field label="Target" hint="optional">
              <input className={inputClass} type="number" step="0.01" min="0" value={target} onChange={(e) => setTarget(e.target.value)} />
            </Field>
          )}
          {type === 'trail' && (
            <Field label="Trail %">
              <input className={inputClass} type="number" step="0.1" min="0.1" value={trail} onChange={(e) => setTrail(e.target.value)} />
            </Field>
          )}
          {type !== 'market' && (
            <Field label="Time in force" hint={tif ? null : 'auto'}>
              <select className={clsx(inputClass, 'font-sans')} value={effTif} onChange={(e) => setTif(e.target.value)}>
                {tifOptions.map((t) => (
                  <option key={t.value} value={t.value}>
                    {t.label}
                  </option>
                ))}
              </select>
            </Field>
          )}
        </div>

        {type === 'bracket' && (
          <div className="rounded-lg bg-surface-2 p-3 text-xs">
            <div className="flex items-end gap-2">
              <Field label="Size by risk $" className="flex-1">
                <input className={inputClass} type="number" min="1" value={risk} onChange={(e) => setRisk(e.target.value)} />
              </Field>
              <Button type="button" size="md" variant="outline" onClick={sizeByRisk} disabled={!perShareRisk}>
                Size
              </Button>
            </div>
            <dl className="num mt-2.5 grid grid-cols-3 gap-2 text-ink-2">
              <div>
                <dt className="font-sans text-[10px] text-ink-3 uppercase">Risk</dt>
                <dd className="text-ink">{perShareRisk && q ? money(perShareRisk * q) : '—'}</dd>
              </div>
              <div>
                <dt className="font-sans text-[10px] text-ink-3 uppercase">% net liq</dt>
                <dd className="text-ink">{perShareRisk && q && netLiq ? pct((perShareRisk * q) / netLiq) : '—'}</dd>
              </div>
              <div>
                <dt className="font-sans text-[10px] text-ink-3 uppercase">Reward:risk</dt>
                <dd className={clsx(rr != null && rr < 1 ? 'text-warn' : 'text-ink')}>{rr ? `${rr.toFixed(2)}R` : '—'}</dd>
              </div>
            </dl>
          </div>
        )}

        {overnight && (
          <p className="text-[11px] text-ink-3">Routes to IBKR's OVERNIGHT venue (needs overnight trading permission). Works 20:00–3:50 ET only.</p>
        )}
        {type !== 'market' && !overnight && (
          <label className="flex items-center gap-2 text-xs text-ink-2">
            <input type="checkbox" checked={effOutsideRth} onChange={(e) => setOutsideRth(e.target.checked)} className="accent-[var(--accent)]" />
            Allow outside regular hours
          </label>
        )}

        {wide && (type === 'market' || type === 'bracket' || type === 'limit') && (
          <p className="flex items-start gap-1.5 text-xs text-warn">
            <AlertTriangle size={13} className="mt-px shrink-0" /> Spread is {pct(quote.spread_pct)}, wider than the 0.40% the algos will pay.
          </p>
        )}

        <Button
          type="submit"
          variant={side === 'BUY' ? 'buy' : 'sell'}
          className="h-10 w-full text-sm font-semibold"
          loading={place.isPending}
          disabled={problems.length > 0}
          title={problems.join(' · ') || undefined}
        >
          {side === 'BUY' ? 'Buy' : 'Sell'} {q || ''} {symbol} {TYPES.find((t) => t.value === type).label.toLowerCase()}
        </Button>
        {problems.length > 0 && q > 0 && <p className="-mt-1 text-center text-[11px] text-ink-3">{problems[0]}</p>}

        <div className="flex items-center gap-2 border-t border-line pt-3">
          <span className="flex items-center gap-1 text-[11px] text-ink-3">
            <Zap size={12} /> Quick ($ preset)
          </span>
          <Button type="button" size="sm" variant="outline" className="ml-auto" loading={quick.isPending && quick.variables === 'BUY'} onClick={() => quickOrder('BUY')}>
            Buy
          </Button>
          <Button type="button" size="sm" variant="outline" loading={quick.isPending && quick.variables === 'SELL'} onClick={() => quickOrder('SELL')}>
            Sell
          </Button>
        </div>
        {live && (
          <Badge tone="loss" className="justify-center">
            LIVE account — orders ask for confirmation
          </Badge>
        )}
      </form>

      <ConfirmDialog
        open={confirming}
        title={`Send ${side} ${q} ${symbol}?`}
        confirmLabel={`Send ${side}`}
        tone={side === 'BUY' ? 'primary' : 'danger'}
        loading={place.isPending}
        onConfirm={send}
        onClose={() => setConfirming(false)}
      >
        {TYPES.find((t) => t.value === type).label} order on the <b className="text-loss">LIVE</b> account
        {notional ? <> for about {money(notional)}</> : null}.
      </ConfirmDialog>
      <ConfirmDialog
        open={!!confirmQuick}
        title={`Quick ${confirmQuick} ${symbol}?`}
        confirmLabel={`Send ${confirmQuick}`}
        tone={confirmQuick === 'BUY' ? 'primary' : 'danger'}
        loading={quick.isPending}
        onConfirm={() => sendQuick(confirmQuick)}
        onClose={() => setConfirmQuick(null)}
      >
        Market order for the backend's preset dollar amount on the <b className="text-loss">LIVE</b> account.
        Against an existing position this exits it (or reverses it if the stock is shortable).
      </ConfirmDialog>
    </Card>
  )
}
