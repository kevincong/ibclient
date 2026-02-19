import { useState, useEffect, useMemo } from 'react'
import './App.css'
import SymbolCard from './components/SymbolCard'
import PositionsPanel from './components/PositionsPanel'
import AccountInfo from './components/AccountInfo'
import Screener from './components/Screener'
import { API_ENDPOINTS, POSITIONS_REFRESH_INTERVAL, WIDGET_LOAD_DELAY } from './config/api'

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
    } catch (err) {
      // Silently fail - positions will show as 0
    }
  }

  useEffect(() => {
    fetchWatchlist()
    fetchPositions()
    const interval = setInterval(fetchPositions, POSITIONS_REFRESH_INTERVAL)
    return () => clearInterval(interval)
  }, [])

  const fetchWatchlist = async () => {
    try {
      setLoading(true)
      const response = await fetch(API_ENDPOINTS.watchlist('rsi'))
      if (!response.ok) {
        throw new Error('Failed to fetch watchlist')
      }
      const data = await response.json()
      setWatchlistSymbols(data.symbols || [])
      setError(null)
    } catch (err) {
      setError(err.message)
      setWatchlistSymbols([])
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="app">
      <header className="app-header">
        <h1>IBKR Trading Platform</h1>
        <p className="watchlist-name">RSI Watchlist</p>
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
          <button onClick={fetchWatchlist} className="retry-btn">Retry</button>
        </div>
      )}

      {!loading && !error && orderedSymbols.length > 0 && (
        <div className="symbols-grid">
          {orderedSymbols.map((symbol, index) => (
            <SymbolCard
              key={symbol}
              symbol={symbol}
              position={positions[symbol]?.position || 0}
              unrealizedPNL={positions[symbol]?.unrealizedPNL || 0}
              loadDelay={index * WIDGET_LOAD_DELAY}
            />
          ))}
        </div>
      )}

      {!loading && !error && orderedSymbols.length === 0 && (
        <div className="empty-message">No symbols in watchlist</div>
      )}

      <div className="screener-panel">
        <Screener />
      </div>

      <div className="bottom-panel">
        <PositionsPanel />
      </div>
    </div>
  )
}

export default App
