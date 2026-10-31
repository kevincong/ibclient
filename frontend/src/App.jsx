import { useState, useEffect, useMemo, useRef } from 'react'
import './App.css'
import SymbolCard from './components/SymbolCard'
import PositionsPanel from './components/PositionsPanel'
import AccountInfo from './components/AccountInfo'
import { API_ENDPOINTS, POSITIONS_REFRESH_INTERVAL, TOP_TRADE_RATE_REFRESH_INTERVAL, WIDGET_LOAD_DELAY } from './config/api'

function App() {
  const [watchlistSymbols, setWatchlistSymbols] = useState([])
  const [positions, setPositions] = useState({})
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)

  // Order: position symbols first, then watchlist (no duplicates)
  const orderedSymbols = useMemo(() => {
    const positionSymbols = Object.keys(positions).filter(s => positions[s]?.position !== 0)
    const positionSet = new Set(positionSymbols)
    const watchlistOnly = watchlistSymbols.filter(s => !positionSet.has(s))
    return [...positionSymbols, ...watchlistOnly]
  }, [positions, watchlistSymbols])

  // Stagger only newly-seen symbols within each render; previously-loaded
  // cards keep their original delay so appended cards don't wait behind them.
  const delayMapRef = useRef(new Map())
  const symbolDelays = useMemo(() => {
    const map = delayMapRef.current
    let unassigned = 0
    const result = {}
    for (const sym of orderedSymbols) {
      if (!map.has(sym)) {
        map.set(sym, unassigned * WIDGET_LOAD_DELAY)
        unassigned++
      }
      result[sym] = map.get(sym)
    }
    return result
  }, [orderedSymbols])

  const fetchPositions = async () => {
    try {
      const response = await fetch(API_ENDPOINTS.positions)
      const data = await response.json()
      if (response.ok && data.success) {
        const posMap = {}
        for (const pos of data.data || []) {
          posMap[pos.symbol] = {
            position: pos.position,
            unrealizedPNL: pos.unrealizedPNL
          }
        }
        setPositions(posMap)
      }
    } catch {
      // Silently fail - positions will show as 0
    }
  }

  // `loading` is only true until the first scan arrives: periodic refreshes
  // must not unmount the cards (that reloads every chart and wipes forms).
  const fetchTopTradeRate = async () => {
    try {
      const res = await fetch(API_ENDPOINTS.topTradeRate)
      if (!res.ok) throw new Error('Failed to fetch Top Trade Rate')
      const { data } = await res.json()
      const symbols = data?.symbols ?? []
      setWatchlistSymbols(prev => {
        const seen = new Set(prev)
        const additions = symbols.filter(s => !seen.has(s))
        return additions.length ? [...prev, ...additions] : prev
      })
      setError(null)
    } catch (err) {
      setError(err.message)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    fetchTopTradeRate()
    fetchPositions()
    const posInterval = setInterval(fetchPositions, POSITIONS_REFRESH_INTERVAL)
    const activeInterval = setInterval(fetchTopTradeRate, TOP_TRADE_RATE_REFRESH_INTERVAL)
    return () => {
      clearInterval(posInterval)
      clearInterval(activeInterval)
    }
  }, [])

  return (
    <div className="app">
      <header className="app-header">
        <h1>IBKR Trading Platform</h1>
        <p className="watchlist-name">Top Trade Rate</p>
      </header>

      <div className="top-bar">
        <AccountInfo />
      </div>

      {loading && (
        <div className="loading-message">Loading watchlist...</div>
      )}

      {error && (
        <div className="error-message">
          Error: {error}
          <button onClick={fetchTopTradeRate} className="retry-btn">Retry</button>
        </div>
      )}

      {orderedSymbols.length > 0 && (
        <div className="symbols-grid">
          {orderedSymbols.map(symbol => (
            <SymbolCard
              key={symbol}
              symbol={symbol}
              position={positions[symbol]?.position || 0}
              unrealizedPNL={positions[symbol]?.unrealizedPNL || 0}
              loadDelay={symbolDelays[symbol]}
            />
          ))}
        </div>
      )}

      {!loading && !error && orderedSymbols.length === 0 && (
        <div className="empty-message">No symbols in watchlist</div>
      )}

      <div className="bottom-panel">
        <PositionsPanel />
      </div>
    </div>
  )
}

export default App
