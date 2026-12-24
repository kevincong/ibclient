import { useState } from 'react'
import clsx from 'clsx'
import { AlertTriangle, Layers, RefreshCw, Sparkles, X } from 'lucide-react'
import {
  useDebounced,
  useHealth,
  useOptionCatalog,
  useOptionChain,
  useOptionPreview,
  useOptionQuotes,
  useOptionRegime,
  useTradeAction,
} from '../lib/hooks'
import { daysTo, expiryLabel, money, optionLabel, pct, price, qty, tone } from '../lib/format'
import { Badge, Button, Card, ConfirmDialog, Empty, Field, Segmented, Spinner, inputClass, Unread } from './ui'
import { useToast } from '../lib/toast'
import PayoffChart from './PayoffChart'

const MAX_LEGS = 4
// Selects hold words, not numbers: the input style without the numeric font.
const selectClass = clsx(inputClass, 'font-sans')
const TREND = {
  strong_uptrend: { label: 'Strong uptrend', tone: 'gain' },
  uptrend: { label: 'Uptrend', tone: 'gain' },
  range: { label: 'Range', tone: 'neutral' },
  downtrend: { label: 'Downtrend', tone: 'loss' },
  strong_downtrend: { label: 'Strong downtrend', tone: 'loss' },
}
const VOL = { low: 'cheap', normal: 'fair', high: 'rich' }

const num = (v) => {
  const n = parseFloat(v)
  return Number.isFinite(n) ? n : null
}
const fixed = (v, d = 2) => (typeof v === 'number' && Number.isFinite(v) ? v.toFixed(d) : '—')
const legKey = (l) => `${l.expiry}:${l.strike}:${l.right}`

// --- regime ---

function Stat({ label, value, title }) {
  return (
    <div title={title}>
      <dt className="text-[10px] font-medium text-ink-3 uppercase">{label}</dt>
      <dd className="num text-sm font-semibold">{value}</dd>
    </div>
  )
}

/** The underlying's trend / volatility read-out and the strategy it calls for. */
function Regime({ query, titles, onPick }) {
  if (query.isLoading) return <Spinner label="Reading the trend…" />
  if (query.isError)
    return (
      <p className="rounded-lg bg-surface-2 px-3 py-2 text-xs text-ink-3">
        No regime analysis: {query.error.message}. You can still pick a strategy below.
      </p>
    )
  const r = query.data
  if (!r) return null
  const ind = r.indicators
  const trend = TREND[r.trend] ?? { label: r.trend, tone: 'neutral' }
  const rec = r.recommendation
  const rank = ind.iv_rank ?? ind.hv_rank
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-1.5">
        <Badge tone={trend.tone}>{trend.label}</Badge>
        <Badge
          tone={r.volatility === 'high' ? 'warn' : 'neutral'}
          title={`Volatility rank ${rank ?? '—'} (from ${r.vol_rank_source === 'iv' ? 'implied vol' : 'realized vol'}): where today sits in its 1-year range`}
        >
          Premium {VOL[r.volatility]}
          {rank != null && ` · rank ${Math.round(rank)}`}
        </Badge>
        {r.squeeze && (
          <Badge tone="accent" title="Short-term volatility has compressed well below its longer-term level: often precedes a breakout">
            Squeeze
          </Badge>
        )}
      </div>
      <dl className="grid grid-cols-4 gap-2">
        <Stat label="ADX" value={fixed(ind.adx, 0)} title="Trend strength: 25+ strong, under 18 ranging" />
        <Stat label="IV" value={ind.iv != null ? pct(ind.iv, { digits: 0 }) : '—'} title="30-day implied volatility" />
        <Stat label="HV 20d" value={ind.hv20 != null ? pct(ind.hv20, { digits: 0 }) : '—'} title="20-day realized volatility" />
        <Stat label="20d move" value={pct(ind.roc20, { digits: 1, sign: true })} />
      </dl>
      <div className="rounded-lg border border-accent/30 bg-accent/5 p-3">
        <div className="flex items-center gap-1.5 text-[11px] font-semibold text-accent uppercase">
          <Sparkles size={12} /> Suggested
        </div>
        <button type="button" className="mt-1 text-left text-sm font-semibold hover:underline" onClick={() => onPick(rec.strategy)}>
          {titles[rec.strategy] ?? rec.strategy}
        </button>
        <p className="mt-0.5 text-xs text-ink-2">{rec.rationale}</p>
        <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[11px] text-ink-3">
          {rec.alternatives.length > 0 && <span>Or:</span>}
          {rec.alternatives.map((a) => (
            <button key={a} type="button" onClick={() => onPick(a)} className="rounded-md bg-surface-3 px-1.5 py-0.5 font-medium text-ink-2 hover:text-ink">
              {titles[a] ?? a}
            </button>
          ))}
          {rec.with_shares && (
            <>
              <span>If you hold the shares:</span>
              <button
                type="button"
                onClick={() => onPick(rec.with_shares)}
                className="rounded-md bg-surface-3 px-1.5 py-0.5 font-medium text-ink-2 hover:text-ink"
              >
                {titles[rec.with_shares] ?? rec.with_shares}
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  )
}

// --- strategy builder ---

function StrategyBuilder({ symbol, regime, catalog, onPreview, busy }) {
  const [strategy, setStrategy] = useState('auto')
  const [sizeBy, setSizeBy] = useState('qty')
  const [quantity, setQuantity] = useState('1')
  const [maxRisk, setMaxRisk] = useState('500')
  const [dte, setDte] = useState('')
  const strategies = catalog.data?.strategies ?? []
  const titles = Object.fromEntries(strategies.map((s) => [s.name, s.title]))
  const chosen = strategies.find((s) => s.name === strategy)
  const recommended = regime.data?.recommendation?.strategy

  const q = parseInt(quantity, 10) || 0
  const risk = num(maxRisk)
  const dteN = dte === '' ? null : parseInt(dte, 10)
  const problem =
    sizeBy === 'qty' && q < 1
      ? 'Enter a quantity'
      : sizeBy === 'risk' && !(risk > 0)
        ? 'Enter a risk budget'
        : dteN != null && !(dteN >= 1)
          ? 'Days to expiry must be 1 or more'
          : null

  const submit = (e) => {
    e.preventDefault()
    if (problem) return
    onPreview({
      path: '/options/strategy/preview',
      body: {
        symbol,
        strategy,
        ...(sizeBy === 'risk' ? { max_risk: risk } : { quantity: q }),
        ...(dteN ? { dte: dteN } : {}),
      },
    })
  }

  return (
    <div className="flex flex-col gap-4">
      <Regime query={regime} titles={titles} onPick={setStrategy} />
      <form onSubmit={submit} className="flex flex-col gap-3">
        <Field label="Strategy">
          <select className={selectClass} value={strategy} onChange={(e) => setStrategy(e.target.value)}>
            <option value="auto">Auto{recommended ? ` — ${titles[recommended] ?? recommended}` : ' (from the regime)'}</option>
            {strategies.map((s) => (
              <option key={s.name} value={s.name}>
                {s.title}
                {s.with_shares ? (s.shares_side < 0 ? ' (shares short)' : ' (shares held)') : ''}
              </option>
            ))}
          </select>
        </Field>
        {chosen && <p className="-mt-1 text-xs text-ink-3">{chosen.notes}</p>}
        {catalog.isError && <p className="-mt-1 text-xs text-warn">The other strategies can't be read: {catalog.error.message}</p>}
        <div className="grid grid-cols-2 gap-3">
          <Field
            label={sizeBy === 'qty' ? 'Contracts' : 'Max loss $'}
            hint={
              <button type="button" className="text-accent hover:underline" onClick={() => setSizeBy(sizeBy === 'qty' ? 'risk' : 'qty')}>
                {sizeBy === 'qty' ? 'size by risk' : 'set contracts'}
              </button>
            }
          >
            {sizeBy === 'qty' ? (
              <input className={inputClass} type="number" min="1" step="1" value={quantity} onChange={(e) => setQuantity(e.target.value)} />
            ) : (
              <input className={inputClass} type="number" min="1" step="any" value={maxRisk} onChange={(e) => setMaxRisk(e.target.value)} />
            )}
          </Field>
          <Field label="Days to expiry">
            <input
              className={inputClass}
              type="number"
              min="1"
              step="1"
              placeholder={chosen ? String(chosen.target_dte) : 'auto'}
              value={dte}
              onChange={(e) => setDte(e.target.value)}
            />
          </Field>
        </div>
        <Button type="submit" variant="primary" loading={busy} disabled={!!problem} title={problem ?? undefined}>
          Build &amp; price
        </Button>
      </form>
    </div>
  )
}

// --- chain / custom legs ---

function ChainPicker({ symbol, onPreview, busy }) {
  const chain = useOptionChain(symbol)
  const [picked, setPicked] = useState(null)
  const [legs, setLegs] = useState([])
  const [quantity, setQuantity] = useState('1')
  const expirations = chain.data?.expirations ?? []
  // Default: the expiry nearest 30 days out.
  const expiry =
    picked ?? [...expirations].filter((e) => daysTo(e) >= 1).sort((a, b) => Math.abs(daysTo(a) - 30) - Math.abs(daysTo(b) - 30))[0] ?? null
  const quotes = useOptionQuotes(symbol, expiry)

  if (chain.isLoading) return <Spinner label="Loading the chain…" />
  if (chain.isError) return <Empty icon={Layers} title="No option chain">{chain.error.message}</Empty>

  const rows = quotes.data?.options ?? []
  const spot = quotes.data?.underlying_price
  const strikes = [...new Set(rows.map((r) => r.strike))].sort((a, b) => a - b)
  const at = (strike, right) => rows.find((r) => r.strike === strike && r.right === right)
  const atm = strikes.length && spot ? strikes.reduce((a, b) => (Math.abs(b - spot) < Math.abs(a - spot) ? b : a)) : null

  const toggle = (row, action) =>
    setLegs((cur) => {
      const same = cur.find((l) => legKey(l) === legKey(row))
      const rest = cur.filter((l) => legKey(l) !== legKey(row))
      if (same?.action === action) return rest
      if (!same && cur.length >= MAX_LEGS) return cur
      return [...rest, { expiry: row.expiry, strike: row.strike, right: row.right, action, ratio: 1 }]
    })
  const legOf = (row) => legs.find((l) => legKey(l) === legKey(row))

  const cell = (row, side) => {
    if (!row) return <td className="px-1.5 py-1 text-right text-ink-3">—</td>
    const action = side === 'bid' ? 'SELL' : 'BUY'
    const active = legOf(row)?.action === action
    return (
      <td className="px-0.5 py-0.5 text-right">
        <button
          type="button"
          onClick={() => toggle(row, action)}
          title={`${action === 'BUY' ? 'Buy at the ask' : 'Sell at the bid'}: ${optionLabel(row)}`}
          className={clsx(
            'num w-full rounded px-1.5 py-0.5 text-right transition',
            active ? (action === 'BUY' ? 'bg-long text-white' : 'bg-short text-white') : 'hover:bg-surface-3',
          )}
        >
          {row[side] != null ? row[side].toFixed(2) : '—'}
        </button>
      </td>
    )
  }
  const greek = (row) => (
    <td className="num px-1.5 py-1 text-right text-ink-3">{row?.delta != null ? row.delta.toFixed(2) : '—'}</td>
  )

  const q = parseInt(quantity, 10) || 0
  return (
    <div className="flex flex-col gap-3">
      <Field label="Expiration" hint={expiry ? `${daysTo(expiry)} days` : null}>
        <select className={selectClass} value={expiry ?? ''} onChange={(e) => setPicked(e.target.value)}>
          {expirations.map((e) => (
            <option key={e} value={e}>
              {expiryLabel(e)} · {daysTo(e)}d
            </option>
          ))}
        </select>
      </Field>

      {quotes.isLoading ? (
        <Spinner label="Quoting…" />
      ) : quotes.isError ? (
        <p className="rounded-lg bg-surface-2 px-3 py-2 text-xs text-ink-3">No quotes: {quotes.error.message}</p>
      ) : (
        <div className="max-h-[300px] overflow-auto rounded-lg border border-line">
          <table className="w-full text-xs">
            <thead className="sticky top-0 bg-surface text-[10px] tracking-wide text-ink-3 uppercase">
              <tr>
                <th colSpan={3} className="px-1.5 pt-1.5 text-center font-semibold text-ink-2">
                  Calls
                </th>
                <th />
                <th colSpan={3} className="px-1.5 pt-1.5 text-center font-semibold text-ink-2">
                  Puts
                </th>
              </tr>
              <tr>
                <th className="px-1.5 py-1 text-right font-medium" title="Call delta">
                  Δ
                </th>
                <th className="px-1.5 py-1 text-right font-medium">Bid</th>
                <th className="px-1.5 py-1 text-right font-medium">Ask</th>
                <th className="px-2 py-1 text-center font-medium">Strike</th>
                <th className="px-1.5 py-1 text-right font-medium">Bid</th>
                <th className="px-1.5 py-1 text-right font-medium">Ask</th>
                <th className="px-1.5 py-1 text-right font-medium" title="Put delta">
                  Δ
                </th>
              </tr>
            </thead>
            <tbody>
              {strikes.map((k) => {
                const c = at(k, 'C')
                const p = at(k, 'P')
                return (
                  <tr key={k} className={clsx('border-t border-line', k === atm && 'bg-accent/5')}>
                    {greek(c)}
                    {cell(c, 'bid')}
                    {cell(c, 'ask')}
                    <td className="num px-2 py-1 text-center font-semibold">
                      {k}
                      {k === atm && <span className="ml-1 font-sans text-[10px] font-normal text-ink-3">ATM</span>}
                    </td>
                    {cell(p, 'bid')}
                    {cell(p, 'ask')}
                    {greek(p)}
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
      <p className="text-[11px] text-ink-3">Click an ask to buy that option or a bid to sell it (up to {MAX_LEGS} legs; click again to remove).</p>

      {legs.length > 0 && (
        <ul className="flex flex-col gap-1">
          {legs.map((l) => (
            <li key={legKey(l)} className="flex items-center justify-between rounded-lg bg-surface-2 px-2.5 py-1.5 text-xs">
              <span className="flex items-center gap-2">
                <span className={clsx('font-semibold', l.action === 'BUY' ? 'text-long' : 'text-short')}>{l.action}</span>
                <span className="num">{optionLabel(l)}</span>
              </span>
              <button type="button" aria-label={`Remove ${optionLabel(l)}`} className="text-ink-3 hover:text-ink" onClick={() => toggle(l, l.action)}>
                <X size={13} />
              </button>
            </li>
          ))}
        </ul>
      )}
      <div className="grid grid-cols-2 items-end gap-3">
        <Field label="Contracts">
          <input className={inputClass} type="number" min="1" step="1" value={quantity} onChange={(e) => setQuantity(e.target.value)} />
        </Field>
        <Button
          variant="primary"
          loading={busy}
          disabled={!legs.length || q < 1}
          onClick={() => onPreview({ path: '/options/order/preview', body: { symbol, legs, quantity: q } })}
        >
          Price legs
        </Button>
      </div>
    </div>
  )
}

// --- preview + order ---

function Risk({ label, value, sub, className }) {
  return (
    <div>
      <dt className="text-[10px] font-medium text-ink-3 uppercase">{label}</dt>
      <dd className={clsx('num text-sm font-semibold', className)}>{value}</dd>
      {sub && <dd className="num text-[11px] text-ink-3">{sub}</dd>}
    </div>
  )
}

/** A priced position: legs, risk, payoff, and the order that would open it. */
function Preview({ data, pricedAt, onRefresh, refreshing, live }) {
  const toast = useToast()
  const session = useHealth().data?.session
  const place = useTradeAction((body) => ({ path: '/options/order', body }))
  const [mode, setMode] = useState('mid')
  const [limit, setLimit] = useState('') // '' = follow the price mode
  const [tif, setTif] = useState('DAY')
  const [confirming, setConfirming] = useState(false)

  const { legs, quantity, multiplier, risk, position_greeks: greeks } = data
  const quoted = mode === 'mid' ? data.net_mid : data.net_natural
  const reference = data.net_mid ?? data.net_natural
  const credit = reference != null ? reference < 0 : legs.every((l) => l.action === 'SELL')
  const entered = num(limit)
  // The backend's limit is signed (+ debit / − credit); the form asks for a
  // positive amount and applies the position's sign.
  const net = limit !== '' ? (entered != null ? Math.abs(entered) * (credit ? -1 : 1) : null) : quoted
  const total = net != null ? Math.abs(net) * multiplier * quantity : null
  const problem = net == null || net === 0 ? (limit !== '' ? 'Enter a limit price' : 'No two-sided quote: enter a limit price') : null

  const send = () =>
    place.mutate(
      {
        symbol: data.symbol,
        legs: legs.map(({ expiry, strike, right, action, ratio }) => ({ expiry, strike, right, action, ratio })),
        quantity,
        limit_price: Math.round(net * 100) / 100,
        tif,
      },
      {
        onSuccess: (r) => toast('success', `${data.title ?? 'Option order'} sent (#${r.orderId}, ${r.status})`),
        onError: (e) => toast('error', e.message),
        onSettled: () => setConfirming(false),
      },
    )

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-sm font-semibold">
            {data.title ?? 'Custom position'} <span className="font-normal text-ink-3">× {quantity}</span>
          </h3>
          <p className="text-xs text-ink-3">
            {data.symbol} at {price(data.underlying_price)}
            {data.shares_held != null && ` · ${qty(data.shares_held)} shares held`}
          </p>
        </div>
        <div className="flex items-center gap-2 text-[11px] text-ink-3">
          {!data.live && <Badge tone="warn">quotes not live</Badge>}
          <span>priced {pricedAt}</span>
          <Button size="sm" variant="ghost" loading={refreshing} onClick={onRefresh} aria-label="Refresh prices">
            {!refreshing && <RefreshCw size={13} />}
          </Button>
        </div>
      </div>

      <div className="overflow-x-auto rounded-lg border border-line">
        <table className="w-full min-w-[440px] text-xs">
          <thead>
            <tr className="text-left text-[10px] tracking-wide text-ink-3 uppercase">
              <th className="px-2.5 py-1.5 font-medium">Leg</th>
              <th className="px-2.5 py-1.5 text-right font-medium">Bid</th>
              <th className="px-2.5 py-1.5 text-right font-medium">Ask</th>
              <th className="px-2.5 py-1.5 text-right font-medium">Mid</th>
              <th className="px-2.5 py-1.5 text-right font-medium">Delta</th>
              <th className="px-2.5 py-1.5 text-right font-medium">IV</th>
            </tr>
          </thead>
          <tbody>
            {legs.map((l) => (
              <tr key={legKey(l)} className="border-t border-line">
                <td className="px-2.5 py-1.5 whitespace-nowrap">
                  <span className={clsx('mr-2 font-semibold', l.action === 'BUY' ? 'text-long' : 'text-short')}>
                    {l.action}
                    {l.ratio > 1 && ` ${l.ratio}×`}
                  </span>
                  <span className="num">{optionLabel(l)}</span>
                </td>
                <td className="num px-2.5 py-1.5 text-right text-ink-2">{fixed(l.bid)}</td>
                <td className="num px-2.5 py-1.5 text-right text-ink-2">{fixed(l.ask)}</td>
                <td className="num px-2.5 py-1.5 text-right">{fixed(l.mid)}</td>
                <td className="num px-2.5 py-1.5 text-right text-ink-2" title={l.greeks_source === 'model' ? 'Estimated (no IB greeks)' : undefined}>
                  {fixed(l.delta)}
                  {l.greeks_source === 'model' && '*'}
                </td>
                <td className="num px-2.5 py-1.5 text-right text-ink-2">{l.iv != null ? pct(l.iv, { digits: 0 }) : '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {data.warnings?.length > 0 && (
        <ul className="flex flex-col gap-1 rounded-lg border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn">
          {data.warnings.map((w) => (
            <li key={w} className="flex items-start gap-1.5">
              <AlertTriangle size={13} className="mt-px shrink-0" /> {w}
            </li>
          ))}
        </ul>
      )}

      {risk ? (
        <>
          <dl className="grid grid-cols-2 gap-x-4 gap-y-3 sm:grid-cols-4">
            <Risk
              label="Max profit"
              value={risk.max_profit != null ? money(risk.max_profit * quantity) : 'Unlimited'}
              className="text-gain"
            />
            <Risk
              label="Max loss"
              value={risk.max_loss != null ? money(risk.max_loss * quantity) : 'Undefined'}
              className="text-loss"
              sub={risk.max_loss == null ? 'not capped' : undefined}
            />
            <Risk label="Breakeven" value={risk.breakevens.length ? risk.breakevens.map((b) => price(b)).join(' / ') : '—'} />
            <Risk
              label="Chance of profit"
              value={risk.pop != null ? pct(risk.pop, { digits: 0 }) : '—'}
              sub="at expiry, model estimate"
            />
          </dl>
          <PayoffChart curve={risk.curve} spot={data.underlying_price} breakevens={risk.breakevens} quantity={quantity} />
          <dl className="grid grid-cols-4 gap-2 border-t border-line pt-3">
            <Stat label="Delta" value={fixed(greeks.delta, 0)} title="Share-equivalent exposure: $ change per $1 move in the stock" />
            <Stat label="Gamma" value={fixed(greeks.gamma, 1)} title="Change in delta per $1 move" />
            <Stat label="Theta / day" value={money(greeks.theta, { sign: true })} title="Time decay per calendar day" />
            <Stat label="Vega" value={money(greeks.vega, { sign: true })} title="$ change per 1 point of implied volatility" />
          </dl>
        </>
      ) : (
        <p className="rounded-lg bg-surface-2 px-3 py-2 text-xs text-ink-3">No risk profile without two-sided quotes on every leg.</p>
      )}

      <div className="flex flex-col gap-3 rounded-lg bg-surface-2 p-3">
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-[auto_1fr_110px]">
          <Field group label="Price at" className="col-span-2 sm:col-span-1">
            <Segmented
              value={limit !== '' ? null : mode}
              onChange={(v) => {
                setMode(v)
                setLimit('')
              }}
              options={[
                { value: 'mid', label: 'Mid' },
                { value: 'natural', label: 'Natural' },
              ]}
              className="h-9 items-center bg-surface-3"
            />
          </Field>
          <Field label={`Limit, net ${credit ? 'credit' : 'debit'}`} hint="per share">
            <input
              className={inputClass}
              type="number"
              min="0"
              step="0.01"
              placeholder={quoted != null ? Math.abs(quoted).toFixed(2) : 'price'}
              value={limit}
              onChange={(e) => setLimit(e.target.value)}
            />
          </Field>
          <Field label="TIF">
            <select className={selectClass} value={tif} onChange={(e) => setTif(e.target.value)}>
              <option value="DAY">DAY</option>
              <option value="GTC">GTC</option>
            </select>
          </Field>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-xs text-ink-2">
            {total != null ? (
              <>
                {credit ? 'Collect' : 'Pay'} <b className="num text-ink">{money(total)}</b> {legs.length > 1 ? 'as one combo order' : ''}
              </>
            ) : (
              problem
            )}
            {session && session !== 'RTH' && <span className="ml-2 text-warn">Market closed: works from the open</span>}
          </span>
          <Button variant={credit ? 'sell' : 'buy'} disabled={!!problem} onClick={() => setConfirming(true)}>
            Place order
          </Button>
        </div>
      </div>

      <ConfirmDialog
        open={confirming}
        title={`Place ${data.title ?? 'option order'} on ${data.symbol}?`}
        confirmLabel="Send order"
        tone={live ? 'danger' : 'primary'}
        loading={place.isPending}
        onConfirm={send}
        onClose={() => setConfirming(false)}
      >
        <ul className="num mb-2 text-xs">
          {legs.map((l) => (
            <li key={legKey(l)}>
              {l.action} {l.ratio * quantity} × {optionLabel(l)}
            </li>
          ))}
        </ul>
        Limit {net != null ? Math.abs(net).toFixed(2) : '—'} net {credit ? 'credit' : 'debit'} ({money(total)} total)
        {risk?.max_loss != null && (
          <>
            , max loss <b>{money(risk.max_loss * quantity)}</b>
          </>
        )}
        , on the <b className={live ? 'text-loss' : undefined}>{live ? 'LIVE' : 'paper'}</b> account.
      </ConfirmDialog>
    </div>
  )
}

// --- positions ---

function OptionPositions({ query, rows, onSelect }) {
  const toast = useToast()
  const [closing, setClosing] = useState(null)
  const close = useTradeAction((conId) => ({ path: `/options/positions/close/${conId}` }))
  if (!query.data) return <Unread query={query} icon={Layers} what="positions" />
  if (!rows.length)
    return (
      <Empty icon={Layers} title="No option positions">
        Options you buy or sell show up here with their expiry and P&amp;L.
      </Empty>
    )
  const totals = rows.reduce((t, r) => ({ value: t.value + (r.marketValue || 0), pnl: t.pnl + (r.unrealizedPNL || 0) }), { value: 0, pnl: 0 })
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[720px] text-sm">
        <thead>
          <tr className="text-left text-[11px] tracking-wide text-ink-3 uppercase">
            {['Contract', 'Qty', 'Expires', 'Avg', 'Mark', 'Value', 'Unrealized', ''].map((h, i) => (
              <th key={h || i} className={clsx('px-3 py-2 font-medium', i > 0 && i < 7 && 'text-right')}>
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => {
            const days = daysTo(r.expiry)
            const mult = Number(r.multiplier) || 100
            return (
              <tr key={r.conId} onClick={() => onSelect(r.symbol)} className="cursor-pointer border-t border-line transition hover:bg-surface-2">
                <td className="px-3 py-2">
                  <div className="font-semibold">{r.symbol}</div>
                  <div className="num text-[11px] text-ink-3">
                    {Number(r.strike)} {r.right === 'C' ? 'Call' : 'Put'}
                  </div>
                </td>
                <td className={clsx('num px-3 py-2 text-right font-medium', r.position > 0 ? 'text-long' : 'text-short')}>
                  {r.position > 0 ? '+' : ''}
                  {qty(r.position)}
                </td>
                <td className="px-3 py-2 text-right">
                  <div className="num">{expiryLabel(r.expiry)}</div>
                  <div className={clsx('num text-[11px]', days != null && days < 7 ? 'text-warn' : 'text-ink-3')}>{days ?? '—'}d left</div>
                </td>
                <td className="num px-3 py-2 text-right text-ink-2">{price(r.avgCost / mult)}</td>
                <td className="num px-3 py-2 text-right">{price(r.marketPrice)}</td>
                <td className="num px-3 py-2 text-right text-ink-2">{money(r.marketValue)}</td>
                <td className={clsx('num px-3 py-2 text-right', tone(r.unrealizedPNL))}>{money(r.unrealizedPNL, { sign: true })}</td>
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
            <td className="px-3 py-2 font-medium uppercase" colSpan={5}>
              Total
            </td>
            <td className="num px-3 py-2 text-right text-ink-2">{money(totals.value)}</td>
            <td className={clsx('num px-3 py-2 text-right', tone(totals.pnl))}>{money(totals.pnl, { sign: true })}</td>
            <td />
          </tr>
        </tfoot>
      </table>
      <ConfirmDialog
        open={!!closing}
        title={closing ? `Close ${closing.symbol} ${optionLabel(closing)}?` : ''}
        confirmLabel="Close position"
        loading={close.isPending}
        onConfirm={() =>
          close.mutate(closing.conId, {
            onSuccess: (r) => toast('success', r.orderId ? `Closing at ${price(r.limitPrice)} (#${r.orderId})` : 'Already flat'),
            onError: (e) => toast('error', e.message),
            onSettled: () => setClosing(null),
          })
        }
        onClose={() => setClosing(null)}
      >
        {closing?.position > 0 ? 'Sells' : 'Buys back'} {qty(Math.abs(closing?.position ?? 0))} contract
        {Math.abs(closing?.position ?? 0) === 1 ? '' : 's'} with a limit at the {closing?.position > 0 ? 'bid' : 'ask'}, after cancelling its
        resting exit orders. Other legs of a spread stay open.
      </ConfirmDialog>
    </div>
  )
}

// --- panel ---

/** Build side (strategy or chain) next to the preview it produced. */
function Workbench({ symbol, tab, live }) {
  const settled = useDebounced(symbol)
  const regime = useOptionRegime(settled === symbol ? symbol : null)
  const catalog = useOptionCatalog()
  const preview = useOptionPreview()
  const [request, setRequest] = useState(null)
  const [pricedAt, setPricedAt] = useState(null)

  const run = (req) => {
    setRequest(req)
    preview.mutate(req, {
      onSuccess: () => setPricedAt(new Date().toLocaleTimeString('en-US', { hour12: false })),
    })
  }

  return (
    <div className="grid grid-cols-[minmax(0,1fr)] gap-5 p-4 lg:grid-cols-[minmax(320px,400px)_minmax(0,1fr)]">
      {tab === 'strategy' ? (
        <StrategyBuilder symbol={symbol} regime={regime} catalog={catalog} onPreview={run} busy={preview.isPending} />
      ) : (
        <ChainPicker symbol={symbol} onPreview={run} busy={preview.isPending} />
      )}
      <div className="min-w-0 lg:border-l lg:border-line lg:pl-5">
        {preview.isError ? (
          <Empty icon={AlertTriangle} title="Couldn't price that">
            {preview.error.message}
          </Empty>
        ) : preview.data ? (
          // Remounts per pricing so the limit box never carries a stale price.
          <Preview key={pricedAt} data={preview.data} pricedAt={pricedAt} onRefresh={() => run(request)} refreshing={preview.isPending} live={live} />
        ) : preview.isPending ? (
          <Spinner label="Quoting the legs…" />
        ) : (
          <Empty icon={Layers} title="Nothing priced yet">
            {tab === 'strategy'
              ? 'Build a strategy to see its legs, cost, max profit and loss, and payoff before placing anything.'
              : 'Pick legs from the chain and price them to see the combined position.'}
          </Empty>
        )}
      </div>
    </div>
  )
}

export default function OptionsPanel({ symbol, query, positions, live, onSelectSymbol }) {
  const [tab, setTab] = useState('strategy')
  return (
    <Card
      title={`Options · ${symbol}`}
      icon={Layers}
      actions={
        <Segmented
          value={tab}
          onChange={setTab}
          options={[
            { value: 'strategy', label: 'Strategy' },
            { value: 'chain', label: 'Chain' },
            { value: 'positions', label: `Positions ${positions.length || ''}` },
          ]}
        />
      }
    >
      {tab === 'positions' ? (
        <OptionPositions query={query} rows={positions} onSelect={onSelectSymbol} />
      ) : (
        // Keyed by symbol and tab: a preview never outlives what it was built for.
        <Workbench key={`${symbol}:${tab}`} symbol={symbol} tab={tab} live={live} />
      )}
    </Card>
  )
}
