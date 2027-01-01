import { Suspense, lazy, useMemo, useState } from 'react'
import { CandlestickChart } from 'lucide-react'
import TopBar from './components/TopBar'
import KpiStrip from './components/KpiStrip'
import Watchlist from './components/Watchlist'
import TradingViewWidget from './components/TradingViewWidget'
import { INTERVALS } from './lib/chart'
import OrderTicket from './components/OrderTicket'
import PositionsTable from './components/PositionsTable'
import ExposureChart from './components/ExposureChart'
import OrdersPanel from './components/OrdersPanel'
import AgentCard from './components/AgentCard'
import NewsCard from './components/NewsCard'
import AlgosPanel from './components/AlgosPanel'
import AllocatorCard from './components/AllocatorCard'
import BacktestPanel from './components/BacktestPanel'
import CalendarCard from './components/CalendarCard'
import ScorecardCard from './components/ScorecardCard'
import OptionsPanel from './components/OptionsPanel'
import OrderBookCard from './components/OrderBookCard'
import ProtectCard from './components/ProtectCard'
import { Badge, Card } from './components/ui'
import { SCANS, scanByKey } from './lib/scans'
import { useAccount, useAlgos, useBacktests, useExecutions, useHealth, useHedges, useOpenOrders, usePnl, usePositions, useScanner } from './lib/hooks'
import { HEDGE_ETFS, accountTotals, algoAttribution, betaCover, holdings, optionCover, optionHoldings, pnlTotals, protectionFor, withHedges } from './lib/insights'
import { money, price, tone } from './lib/format'

// The charting library is a third of the bundle: load it with the chart.
const LiveChart = lazy(() => import('./components/LiveChart'))

/** Which chart the desk shows (remembered): live IBKR candles or the TradingView widget. */
function loadChart() {
  const fallback = { source: 'live', interval: '1m' }
  try {
    return { ...fallback, ...JSON.parse(localStorage.getItem('chart') || '{}') }
  } catch {
    return fallback
  }
}

/** The watchlist's scan (remembered per browser). */
function loadScan() {
  try {
    return scanByKey(localStorage.getItem('scan')).key
  } catch {
    return SCANS[0].key
  }
}

const SEGMENT = 'px-2 py-1 text-[11px] font-medium transition-colors'

function ChartControls({ chart, onChange }) {
  const live = chart.source === 'live'
  return (
    <span className="flex items-center gap-2">
      {live && (
        <span className="flex overflow-hidden rounded-md border border-line" role="group" aria-label="Interval">
          {INTERVALS.map((i) => (
            <button
              key={i.key}
              type="button"
              aria-pressed={chart.interval === i.key}
              onClick={() => onChange({ ...chart, interval: i.key })}
              className={`${SEGMENT} num ${chart.interval === i.key ? 'bg-surface-3 text-ink' : 'text-ink-3 hover:text-ink-2'}`}
            >
              {i.label}
            </button>
          ))}
        </span>
      )}
      <span className="flex overflow-hidden rounded-md border border-line" role="group" aria-label="Chart source">
        {[
          ['live', 'Live · IBKR', 'Candles from your IBKR feed: no exchange delay'],
          ['tradingview', 'TradingView', 'TradingView widget: drawing tools and studies, exchange-delayed data'],
        ].map(([key, label, title]) => (
          <button
            key={key}
            type="button"
            title={title}
            aria-pressed={chart.source === key}
            onClick={() => onChange({ ...chart, source: key })}
            className={`${SEGMENT} ${chart.source === key ? 'bg-surface-3 text-ink' : 'text-ink-3 hover:text-ink-2'}`}
          >
            {label}
          </button>
        ))}
      </span>
    </span>
  )
}

export default function App() {
  const health = useHealth()
  const account = useAccount()
  const pnl = usePnl()
  const positions = usePositions()
  const openOrders = useOpenOrders()
  const executions = useExecutions()
  const [scanKey, setScanKeyState] = useState(loadScan)
  const scan = scanByKey(scanKey)
  const scanner = useScanner(scan)
  const setScanKey = (key) => {
    setScanKeyState(key)
    try {
      localStorage.setItem('scan', key)
    } catch {
      // storage unavailable: the choice just won't persist
    }
  }
  const algos = useAlgos()
  const backtests = useBacktests()
  const [picked, setPicked] = useState(null)
  // The new-backtest form's initial values (null = closed); an algo card opens it too.
  const [backtestDraft, setBacktestDraft] = useState(null)
  const [chart, setChartState] = useState(loadChart)
  const setChart = (next) => {
    setChartState(next)
    try {
      localStorage.setItem('chart', JSON.stringify(next))
    } catch {
      // storage unavailable: the choice just won't persist
    }
  }

  const optionRows = useMemo(() => optionHoldings(positions.data), [positions.data])
  const attribution = useMemo(() => algoAttribution(algos.data), [algos.data])
  const stockRows = useMemo(
    () => holdings(positions.data).map((p) => ({ ...p, protection: protectionFor(p, openOrders.data) })),
    [positions.data, openOrders.data],
  )
  // Until the open orders and the algos have been read, or once their reads fail (the last good answer is
  // kept: a stop in it may have filled, or a new one be missing), a position's stops and owner aren't
  // known: it is neither protected, nor unprotected, nor offered a (second) stop.
  const ordersKnown = !!openOrders.data && !openOrders.isError
  const stopsKnown = ordersKnown && !!algos.data && !algos.isError
  // Manual positions that neither stops nor options fully cover: priced for
  // the Protect card (and checked for a market hedge in VOO / IYW).
  const exposed = useMemo(
    () =>
      stockRows.filter(
        (r) => stopsKnown && !attribution[r.symbol] && (r.protection.covered || 0) + optionCover(r, optionRows) < Math.abs(r.position),
      ),
    [stockRows, optionRows, attribution, stopsKnown],
  )
  const hedgeQueries = useHedges(useMemo(() => exposed.map(({ symbol, position }) => ({ symbol, position })), [exposed]))
  const hedgeData = Object.fromEntries(Object.entries(hedgeQueries).map(([s, q]) => [s, q.data]))
  const hedgeKey = JSON.stringify(hedgeData)
  const rows = useMemo(() => {
    const { covered, legs } = betaCover(
      exposed.filter((r) => !HEDGE_ETFS.includes(r.symbol)),
      JSON.parse(hedgeKey),
      stockRows.filter((r) => !attribution[r.symbol]),
    )
    return stockRows.map((r) => {
      const p = withHedges(
        r.protection,
        Math.abs(r.position),
        optionCover(r, optionRows),
        covered[r.symbol],
        legs.has(r.symbol) && !attribution[r.symbol],
      )
      // An algo that holds without a broker stop by design (dual momentum,
      // RSI pullback, pairs ...) isn't "unprotected": its exit is its rule.
      const byDesign = p.status === 'none' && attribution[r.symbol]?.stopExpected === false
      const unknown = !byDesign && (ordersKnown ? !stopsKnown && p.status === 'none' : true)
      return { ...r, protection: byDesign ? { ...p, status: 'design' } : unknown ? { ...p, status: 'unknown' } : p }
    })
  }, [stockRows, exposed, optionRows, attribution, hedgeKey, stopsKnown, ordersKnown])
  // Manual VOO / IYW shares held: a new hedge must not go the other way (IB nets).
  const hedgeHoldings = Object.fromEntries(
    rows.filter((r) => HEDGE_ETFS.includes(r.symbol) && !attribution[r.symbol]).map((r) => [r.symbol, r.position]),
  )
  // Shown once its hedges are priced (or failed), so a hedged position doesn't flash.
  const protectCandidates = rows
    .filter((r) => !attribution[r.symbol] && (r.protection.status === 'none' || r.protection.status === 'partial'))
    .map((row) => ({ row, hedge: hedgeQueries[row.symbol] }))
    .filter((c) => c.hedge && !c.hedge.isPending)
  const algoTitles = useMemo(() => Object.fromEntries((algos.data ?? []).map((a) => [a.key, a.title])), [algos.data])
  const backtestable = useMemo(() => new Set((backtests.data?.algos ?? []).map((a) => a.key)), [backtests.data])

  const stats = useMemo(() => {
    const { base, usdRate, totals: acct } = accountTotals(account.data)
    const netLiq = acct.NetLiquidation ?? null
    // Position values are USD; account values are in the base currency.
    // Ratios between them use net liq converted to USD.
    const netLiqUsd = netLiq != null && usdRate ? netLiq / usdRate : null
    const gross = acct.GrossPositionValue ?? null
    const fills = executions.data ?? []
    return {
      base,
      netLiq,
      netLiqUsd,
      usdRate,
      pnl: pnlTotals(pnl.data),
      gross,
      leverage: netLiq && gross != null ? gross / netLiq : null,
      openRisk: positions.data && stopsKnown ? rows.reduce((a, r) => a + (r.protection.riskToStop || 0), 0) : null,
      unprotected: rows.filter((r) => r.protection.status === 'none').length,
      noStop: rows.filter((r) => r.protection.status === 'design').length,
      buyingPower: acct.BuyingPower ?? null,
      cushion: netLiq && acct.ExcessLiquidity != null ? acct.ExcessLiquidity / netLiq : null,
      commissions: fills.reduce((a, f) => a + (f.commission || 0), 0),
      fills: executions.data ? fills.length : null,
      positions: positions.data ? rows.length : null,
    }
  }, [account.data, pnl.data, rows, executions.data, positions.data, stopsKnown])

  // The desk opens on the first position (else the first scanned name) and stays there until the user
  // picks another: following the list would move the ticket, and its Quick buttons, to another stock
  // whenever an algo opens or closes a position.
  const opening = rows[0]?.symbol ?? (positions.isPending || scanner.isPending ? null : (scanner.data?.symbols?.[0] ?? 'SPY'))
  if (!picked && opening) setPicked(opening)
  const selected = picked ?? opening ?? 'SPY'
  const selectedPos = rows.find((r) => r.symbol === selected) ?? null
  const live = health.data?.mode === 'live_trading'

  return (
    <div className="min-h-screen">
      <TopBar />
      <main className="mx-auto flex max-w-[1800px] flex-col gap-4 p-4">
        <KpiStrip stats={stats} dayLoss={health.data?.day_loss} />

        <div className="grid grid-cols-[minmax(0,1fr)] gap-4 lg:h-[640px] lg:grid-cols-[230px_minmax(0,1fr)_340px] lg:grid-rows-[minmax(0,1fr)]">
          <div className="h-[320px] lg:h-full">
            <Watchlist scanner={scanner} scan={scan} onScan={setScanKey} held={rows} selected={selected} onSelect={setPicked} attribution={attribution} />
          </div>
          <Card
            title={selected}
            icon={CandlestickChart}
            className="h-[420px] overflow-hidden lg:h-full"
            headerClassName="max-sm:flex-wrap max-sm:[&>div]:flex-wrap" // a phone has no room for the position and the buttons in one row
            bodyClassName="relative"
            actions={
              <>
                {selectedPos ? (
                <span className="flex items-center gap-2 text-xs">
                  <Badge tone={selectedPos.position > 0 ? 'accent' : 'loss'}>
                    {selectedPos.position > 0 ? 'LONG' : 'SHORT'} {Math.abs(selectedPos.position)}
                  </Badge>
                  <span className="num text-ink-3">@ {price(selectedPos.avgCost)}</span>
                  <span className={`num font-semibold ${tone(selectedPos.unrealizedPNL)}`}>{money(selectedPos.unrealizedPNL, { sign: true })}</span>
                </span>
                ) : null}
                <ChartControls chart={chart} onChange={setChart} />
              </>
            }
          >
            {chart.source === 'live' ? (
              <Suspense fallback={null}>
                <LiveChart key={selected} symbol={selected} interval={INTERVALS.find((i) => i.key === chart.interval) ?? INTERVALS[0]} position={selectedPos} />
              </Suspense>
            ) : (
              <TradingViewWidget symbol={selected} />
            )}
          </Card>
          <div className="lg:h-full lg:min-h-0 [&>section]:h-full">
            <OrderTicket key={selected} symbol={selected} position={selectedPos} netLiq={stats.netLiqUsd} live={live} />
          </div>
        </div>

        <ProtectCard candidates={protectCandidates} hedgeHoldings={hedgeHoldings} live={live} />

        <OrderBookCard selected={selected} algos={algos.data} onSelectSymbol={setPicked} />

        <OptionsPanel symbol={selected} query={positions} positions={optionRows} live={live} onSelectSymbol={setPicked} />

        <div className="grid grid-cols-[minmax(0,1fr)] gap-4 xl:grid-cols-[minmax(0,1fr)_380px]">
          <div className="flex min-w-0 flex-col gap-4">
            <PositionsTable query={positions} rows={rows} netLiq={stats.netLiqUsd} attribution={attribution} selected={selected} onSelect={setPicked} />
            <OrdersPanel openOrders={openOrders} executions={executions} />
          </div>
          <ExposureChart query={positions} rows={rows} netLiq={stats.netLiqUsd} />
        </div>

        <AlgosPanel
          query={algos}
          session={health.data?.session}
          live={live}
          onSelectSymbol={setPicked}
          backtestable={backtestable}
          onBacktest={(key) => {
            setBacktestDraft({ algo: key })
            document.getElementById('backtests')?.scrollIntoView({ behavior: 'smooth' })
          }}
        />

        <AllocatorCard live={live} />

        <AgentCard onSelectSymbol={setPicked} />

        <NewsCard onSelectSymbol={setPicked} />

        <CalendarCard titles={algoTitles} mode={health.data?.mode} accountUsd={stats.netLiqUsd} usdRate={stats.usdRate} />

        <ScorecardCard titles={algoTitles} />

        <div id="backtests" className="scroll-mt-4">
          <BacktestPanel query={backtests} titles={algoTitles} draft={backtestDraft} onDraft={setBacktestDraft} />
        </div>
      </main>
    </div>
  )
}
