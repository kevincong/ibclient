import { useState } from 'react'
import clsx from 'clsx'
import { ListOrdered, X } from 'lucide-react'
import { useTradeAction } from '../lib/hooks'
import { money, optionLabel, price, qty, tone } from '../lib/format'
import { Badge, Button, Card, Empty, Segmented, StaleNote, Unread } from './ui'
import { useToast } from '../lib/toast'

function orderPrice(o) {
  if (o.orderType.startsWith('TRAIL')) {
    const parts = []
    if (o.trailingPercent) parts.push(`${o.trailingPercent}%`)
    if (o.trailStopPrice) parts.push(`@ ${price(o.trailStopPrice)}`)
    return parts.join(' ') || '—'
  }
  if (o.orderType === 'STP LMT') return `${price(o.auxPrice)} / ${price(o.limitPrice)}`
  if (o.orderType === 'STP') return price(o.auxPrice)
  if (o.orderType === 'LMT') return price(o.limitPrice)
  return 'MKT'
}

const th = 'px-3 py-2 font-medium'

/** What an order / fill trades beyond the underlying: an option's terms, or a multi-leg combo. */
function Instrument({ row }) {
  if (row.secType === 'OPT' && row.strike) return <div className="num text-[11px] font-normal text-ink-2">{optionLabel(row)}</div>
  if (row.secType === 'BAG')
    return <div className="text-[11px] font-normal text-ink-2">Option combo · {row.comboLegs?.length ?? '?'} legs</div>
  return null
}

/** Combo limits are net premiums: negative = a credit received. */
function limitLabel(o) {
  if (o.secType !== 'BAG' || o.limitPrice == null) return orderPrice(o)
  return `${Math.abs(o.limitPrice).toFixed(2)} ${o.limitPrice < 0 ? 'cr' : 'db'}`
}

/** Who placed an order (IB orderRef): algo:<key> or manual:<where>. */
function Source({ ref_ }) {
  if (!ref_) return <div className="text-[10px] font-normal text-ink-3">untagged</div>
  const [kind, who] = ref_.split(':')
  return (
    <div className={clsx('text-[10px] font-medium', kind === 'algo' ? 'text-accent' : 'text-ink-3')} title={ref_}>
      {kind === 'algo' ? `algo · ${who}` : `manual · ${who ?? ''}`}
    </div>
  )
}

function WorkingOrders({ query }) {
  const toast = useToast()
  const cancel = useTradeAction((id) => ({ path: `/orders/cancel/${id}` }))
  const orders = query.data ?? []
  if (!query.data) return <Unread query={query} icon={ListOrdered} what="open orders" />
  if (!orders.length) return <Empty icon={ListOrdered} title="No working orders" />
  return (
    <table className="w-full min-w-[640px] text-sm">
      <thead>
        <tr className="text-left text-[11px] tracking-wide text-ink-3 uppercase">
          <th className={th}>Symbol</th>
          <th className={th}>Side</th>
          <th className={th}>Type</th>
          <th className={clsx(th, 'text-right')}>Filled / Qty</th>
          <th className={clsx(th, 'text-right')}>Price</th>
          <th className={th}>TIF</th>
          <th className={th}>Status</th>
          <th className={th} />
        </tr>
      </thead>
      <tbody>
        {orders.map((o) => (
          <tr key={o.orderId} className="border-t border-line">
            <td className="px-3 py-2 font-semibold">
              {o.symbol}
              {o.parentId && <span className="ml-1.5 text-[11px] font-normal text-ink-3">↳ #{o.parentId}</span>}
              <Instrument row={o} />
              <Source ref_={o.orderRef} />
            </td>
            <td className={clsx('px-3 py-2 text-xs font-semibold', o.action === 'BUY' ? 'text-long' : 'text-short')}>{o.action}</td>
            <td className="px-3 py-2 text-xs text-ink-2">{o.orderType}</td>
            <td className="num px-3 py-2 text-right">
              {qty(o.filled)} / {qty(o.quantity)}
            </td>
            <td className="num px-3 py-2 text-right">{limitLabel(o)}</td>
            <td className="px-3 py-2 text-xs text-ink-2">
              {o.tif}
              {o.outsideRth && <span className="ml-1 text-ink-3">+ext</span>}
            </td>
            <td className="px-3 py-2">
              <Badge tone={o.status === 'Submitted' ? 'accent' : 'neutral'} title={o.messages?.join('\n') || undefined}>
                {o.status}
              </Badge>
            </td>
            <td className="px-3 py-2 text-right">
              <Button
                size="sm"
                variant="ghost"
                loading={cancel.isPending && cancel.variables === o.orderId}
                onClick={() =>
                  cancel.mutate(o.orderId, {
                    onSuccess: () => toast('success', `Cancel sent for #${o.orderId}`),
                    onError: (e) => toast('error', e.message),
                  })
                }
                aria-label={`Cancel order ${o.orderId}`}
              >
                <X size={13} />
              </Button>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function Fills({ query }) {
  const fills = [...(query.data ?? [])].sort((a, b) => (b.time ?? '').localeCompare(a.time ?? ''))
  if (!query.data) return <Unread query={query} icon={ListOrdered} what="fills" />
  if (!fills.length) return <Empty icon={ListOrdered} title="No fills today" />
  const time = (iso) => (iso ? new Date(iso).toLocaleTimeString('en-US', { timeZone: 'America/New_York', hour12: false }) : '—')
  return (
    <table className="w-full min-w-[640px] text-sm">
      <thead>
        <tr className="text-left text-[11px] tracking-wide text-ink-3 uppercase">
          <th className={th}>Time ET</th>
          <th className={th}>Symbol</th>
          <th className={th}>Side</th>
          <th className={clsx(th, 'text-right')}>Qty</th>
          <th className={clsx(th, 'text-right')}>Price</th>
          <th className={clsx(th, 'text-right')}>Comm.</th>
          <th className={clsx(th, 'text-right')}>Realized</th>
        </tr>
      </thead>
      <tbody>
        {fills.map((f) => (
          <tr key={f.execId} className="border-t border-line">
            <td className="num px-3 py-2 text-xs text-ink-2">{time(f.time)}</td>
            <td className="px-3 py-2 font-semibold">
              {f.symbol}
              <Instrument row={f} />
              <Source ref_={f.orderRef} />
            </td>
            <td className={clsx('px-3 py-2 text-xs font-semibold', f.side === 'BOT' ? 'text-long' : 'text-short')}>
              {f.side === 'BOT' ? 'BUY' : f.side === 'SLD' ? 'SELL' : f.side}
            </td>
            <td className="num px-3 py-2 text-right">{qty(f.shares)}</td>
            <td className="num px-3 py-2 text-right">{price(f.price)}</td>
            <td className="num px-3 py-2 text-right text-ink-3">{f.commission != null ? money(f.commission) : '—'}</td>
            <td className={clsx('num px-3 py-2 text-right', tone(f.realizedPNL))}>{f.realizedPNL ? money(f.realizedPNL, { sign: true }) : '—'}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

export default function OrdersPanel({ openOrders, executions }) {
  const [tab, setTab] = useState('working')
  return (
    <Card
      title="Orders"
      icon={ListOrdered}
      actions={
        <Segmented
          value={tab}
          onChange={setTab}
          options={[
            { value: 'working', label: `Working ${openOrders.data?.length ?? ''}` },
            { value: 'fills', label: `Fills ${executions.data?.length ?? ''}` },
          ]}
        />
      }
      bodyClassName="max-h-[420px] overflow-auto"
    >
      {tab === 'working' ? <StaleNote query={openOrders} what="open orders" /> : <StaleNote query={executions} what="fills" />}
      {tab === 'working' ? <WorkingOrders query={openOrders} /> : <Fills query={executions} />}
    </Card>
  )
}
