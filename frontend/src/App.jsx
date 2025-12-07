import { useState } from 'react'
import './App.css'
import TradingViewWidget from './components/TradingViewWidget'
import OrderForm from './components/OrderForm'
import PositionsPanel from './components/PositionsPanel'
import AccountInfo from './components/AccountInfo'

function App() {
  const [symbol, setSymbol] = useState('AAPL')

  return (
    <div className="app">
      <header className="app-header">
        <h1>IBKR Trading Platform</h1>
      </header>

      <div className="app-container">
        <div className="left-panel">
          <AccountInfo />
          <OrderForm />
        </div>

        <div className="main-panel">
          <div className="symbol-selector">
            <label>Symbol: </label>
            <input
              type="text"
              value={symbol}
              onChange={(e) => setSymbol(e.target.value.toUpperCase())}
              placeholder="Enter symbol"
            />
          </div>
          <TradingViewWidget symbol={symbol} height="600" />
        </div>
      </div>

      <div className="bottom-panel">
        <PositionsPanel />
      </div>
    </div>
  )
}

export default App
