import { useState, useEffect } from 'react'
import './App.css'
import SymbolCard from './components/SymbolCard'
import PositionsPanel from './components/PositionsPanel'
import AccountInfo from './components/AccountInfo'
import { API_ENDPOINTS } from './config/api'

function App() {
  const [symbols, setSymbols] = useState([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)

  useEffect(() => {
    fetchWatchlist()
  }, [])

  const fetchWatchlist = async () => {
    try {
      setLoading(true)
      const response = await fetch(API_ENDPOINTS.watchlist('rsi'))
      if (!response.ok) {
        throw new Error('Failed to fetch watchlist')
      }
      const data = await response.json()
      setSymbols(data.symbols || [])
      setError(null)
    } catch (err) {
      setError(err.message)
      setSymbols([])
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

      {!loading && !error && symbols.length > 0 && (
        <div className="symbols-grid">
          {symbols.map(symbol => (
            <SymbolCard key={symbol} symbol={symbol} />
          ))}
        </div>
      )}

      {!loading && !error && symbols.length === 0 && (
        <div className="empty-message">No symbols in watchlist</div>
      )}

      <div className="bottom-panel">
        <PositionsPanel />
      </div>
    </div>
  )
}

export default App
