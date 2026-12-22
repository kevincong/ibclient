import clsx from 'clsx'
import { ShieldAlert } from 'lucide-react'
import { money, pct, tone } from '../lib/format'

function Kpi({ label, value, sub, valueClass, subClass, title }) {
  return (
    <div className="min-w-0 rounded-xl border border-line bg-surface px-4 py-3" title={title}>
      <div className="truncate text-[11px] font-medium tracking-wide text-ink-3 uppercase">{label}</div>
      <div className={clsx('num mt-1 truncate text-lg font-semibold', valueClass ?? 'text-ink')}>{value}</div>
      <div className={clsx('num mt-0.5 truncate text-xs', subClass ?? 'text-ink-3')}>{sub ?? ' '}</div>
    </div>
  )
}

/**
 * Account health at a glance. `stats` comes from App so every panel derives
 * from the same snapshot.
 */
export default function KpiStrip({ stats }) {
  const { base, netLiq, netLiqUsd, pnl, gross, leverage, openRisk, unprotected, noStop, buyingPower, cushion, commissions, fills, positions } = stats
  // Account-level values are in the account's base currency; position-derived
  // ones (risk to stops, fees) are USD.
  const acct = (v, opts) => money(v, { currency: base, ...opts })
  const of = (v) => (netLiq && typeof v === 'number' ? pct(v / netLiq, { sign: true }) + ' of net liq' : null)

  return (
    <div className="grid grid-cols-2 gap-3 sm:grid-cols-4 xl:grid-cols-8">
      <Kpi
        label="Net liquidation"
        value={acct(netLiq)}
        sub={`${base} · ${positions ?? '—'} position${positions === 1 ? '' : 's'}`}
        title={netLiqUsd && base !== 'USD' ? `≈ ${money(netLiqUsd)} USD` : undefined}
      />
      <Kpi label="Day P&L" value={acct(pnl.daily, { sign: true })} valueClass={tone(pnl.daily)} sub={of(pnl.daily)} />
      <Kpi label="Unrealized" value={acct(pnl.unrealized, { sign: true })} valueClass={tone(pnl.unrealized)} sub="open positions" />
      <Kpi
        label="Realized today"
        value={acct(pnl.realized, { sign: true })}
        valueClass={tone(pnl.realized)}
        sub={fills != null ? `${fills} fill${fills === 1 ? '' : 's'} · ${money(Math.abs(commissions || 0))} fees` : 'fills unknown'}
      />
      <Kpi
        label="Gross exposure"
        value={acct(gross, { compact: true })}
        sub={leverage != null ? `${leverage.toFixed(2)}× leverage` : null}
        subClass={leverage > 1 ? 'text-warn' : undefined}
        title="Gross position value / net liquidation"
      />
      <Kpi
        label="Open risk to stops"
        value={money(openRisk, { compact: true })}
        sub={
          openRisk == null ? (
            'stops unknown'
          ) : unprotected > 0 ? (
            <span className="inline-flex items-center gap-1">
              <ShieldAlert size={12} /> {unprotected} unprotected
            </span>
          ) : noStop > 0 ? (
            `${noStop} without a stop by design`
          ) : netLiqUsd && openRisk ? (
            `${pct(openRisk / netLiqUsd)} of net liq`
          ) : (
            'all positions stopped'
          )
        }
        subClass={unprotected > 0 ? 'text-loss font-semibold' : undefined}
        title="Loss if every protective stop fills at its trigger. Positions without a stop have unbounded risk and aren't counted."
      />
      <Kpi label="Buying power" value={acct(buyingPower, { compact: true })} />
      <Kpi
        label="Margin cushion"
        value={cushion != null ? pct(cushion, { digits: 1 }) : '—'}
        valueClass={cushion != null && cushion < 0.1 ? 'text-loss' : cushion != null && cushion < 0.25 ? 'text-warn' : undefined}
        sub="excess liq / NLV"
        title="Below ~10% IBKR may start liquidating"
      />
    </div>
  )
}
