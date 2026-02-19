import { useState, useEffect, useRef, useCallback } from 'react'
import { API_ENDPOINTS } from '../config/api'
import './Screener.css'

const INTERVALS = [
  { value: '1m', label: '1m' },
  { value: '5m', label: '5m' },
  { value: '15m', label: '15m' },
  { value: '1h', label: '1h' },
  { value: '4h', label: '4h' },
  { value: '1d', label: '1D' },
  { value: '1W', label: '1W' },
]

const RECOMMENDATION_COLORS = {
  STRONG_BUY: '#00c853',
  BUY: '#69f0ae',
  NEUTRAL: '#90a4ae',
  SELL: '#ff6b6b',
  STRONG_SELL: '#d32f2f',
}

function fmt(val, decimals = 2) {
  if (val === null || val === undefined) return '—'
  return Number(val).toFixed(decimals)
}

function RecommendationBadge({ value }) {
  if (!value) return <span className="rec-badge neutral">—</span>
  const color = RECOMMENDATION_COLORS[value] || '#90a4ae'
  const label = value.replace('_', ' ')
  return (
    <span className="rec-badge" style={{ background: color }}>
      {label}
    </span>
  )
}

function IndicatorBadge({ value, trueLabel = 'Yes', falseLabel = 'No' }) {
  if (value === null || value === undefined) return <span className="ind-badge neutral">—</span>
  return (
    <span className={`ind-badge ${value ? 'bull' : 'bear'}`}>
      {value ? trueLabel : falseLabel}
    </span>
  )
}

export default function Screener() {
  const [presets, setPresets] = useState([])
  const [selectedPresets, setSelectedPresets] = useState([])
  const [interval, setInterval] = useState('1d')
  const [watchlist, setWatchlist] = useState('rsi')
  const [customSymbols, setCustomSymbols] = useState('')
  const [results, setResults] = useState(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState(null)
  const [autoRefresh, setAutoRefresh] = useState(false)
  const [refreshInterval, setRefreshInterval] = useState(60)
  const [countdown, setCountdown] = useState(0)
  const timerRef = useRef(null)
  const countdownRef = useRef(null)

  useEffect(() => {
    fetch(API_ENDPOINTS.screenerPresets)
      .then(r => r.json())
      .then(data => setPresets(data.presets || []))
      .catch(() => {})
  }, [])

  const buildCriteria = useCallback(() => {
    return presets
      .filter(p => selectedPresets.includes(p.id))
      .flatMap(p => p.criteria)
  }, [presets, selectedPresets])

  const runScan = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const symbols = customSymbols
        .split(/[\s,]+/)
        .map(s => s.trim().toUpperCase())
        .filter(Boolean)
      const body = {
        watchlist: watchlist || undefined,
        symbols: symbols.length ? symbols : undefined,
        interval,
        criteria: buildCriteria(),
      }
      const res = await fetch(API_ENDPOINTS.screenerScan, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      const data = await res.json()
      if (!res.ok) throw new Error(data.detail || 'Scan failed')
      setResults(data)
    } catch (err) {
      setError(err.message)
    } finally {
      setLoading(false)
    }
  }, [watchlist, customSymbols, interval, buildCriteria])

  // Auto-refresh logic
  useEffect(() => {
    if (timerRef.current) clearInterval(timerRef.current)
    if (countdownRef.current) clearInterval(countdownRef.current)
    if (!autoRefresh) { setCountdown(0); return }

    setCountdown(refreshInterval)
    timerRef.current = setInterval(() => {
      runScan()
      setCountdown(refreshInterval)
    }, refreshInterval * 1000)

    countdownRef.current = setInterval(() => {
      setCountdown(prev => (prev > 0 ? prev - 1 : 0))
    }, 1000)

    return () => {
      clearInterval(timerRef.current)
      clearInterval(countdownRef.current)
    }
  }, [autoRefresh, refreshInterval, runScan])

  function togglePreset(id) {
    setSelectedPresets(prev =>
      prev.includes(id) ? prev.filter(p => p !== id) : [...prev, id]
    )
  }

  return (
    <div className="screener">
      <div className="screener-header">
        <h2>Stock Screener</h2>
        <p className="screener-subtitle">
          Monitor stocks against technical indicator criteria using TradingView data
        </p>
      </div>

      <div className="screener-controls">
        {/* Source */}
        <div className="control-group">
          <label>Watchlist</label>
          <select value={watchlist} onChange={e => setWatchlist(e.target.value)}>
            <option value="rsi">RSI Watchlist</option>
            <option value="">None</option>
          </select>
        </div>

        <div className="control-group">
          <label>Extra Symbols</label>
          <input
            type="text"
            placeholder="e.g. SPY, QQQ, AMZN"
            value={customSymbols}
            onChange={e => setCustomSymbols(e.target.value)}
          />
        </div>

        {/* Interval */}
        <div className="control-group">
          <label>Interval</label>
          <div className="interval-buttons">
            {INTERVALS.map(iv => (
              <button
                key={iv.value}
                className={`interval-btn ${interval === iv.value ? 'active' : ''}`}
                onClick={() => setInterval(iv.value)}
              >
                {iv.label}
              </button>
            ))}
          </div>
        </div>

        {/* Preset criteria */}
        <div className="control-group full-width">
          <label>
            Filter Criteria{' '}
            <span className="label-note">(select one or more — all must match)</span>
          </label>
          <div className="preset-buttons">
            {presets.map(p => (
              <button
                key={p.id}
                className={`preset-btn ${selectedPresets.includes(p.id) ? 'active' : ''}`}
                onClick={() => togglePreset(p.id)}
                title={p.description}
              >
                {p.name}
              </button>
            ))}
          </div>
        </div>

        {/* Actions */}
        <div className="screener-actions">
          <button
            className="scan-btn"
            onClick={runScan}
            disabled={loading}
          >
            {loading ? 'Scanning…' : 'Run Scan'}
          </button>

          <label className="auto-refresh-label">
            <input
              type="checkbox"
              checked={autoRefresh}
              onChange={e => setAutoRefresh(e.target.checked)}
            />
            Auto-refresh every
            <select
              value={refreshInterval}
              onChange={e => setRefreshInterval(Number(e.target.value))}
              disabled={!autoRefresh}
            >
              <option value={30}>30s</option>
              <option value={60}>60s</option>
              <option value={120}>2m</option>
              <option value={300}>5m</option>
            </select>
          </label>

          {autoRefresh && countdown > 0 && (
            <span className="countdown">Next scan in {countdown}s</span>
          )}
        </div>
      </div>

      {error && (
        <div className="screener-error">Error: {error}</div>
      )}

      {results && (
        <div className="screener-results">
          <div className="results-summary">
            Scanned <strong>{results.scanned}</strong> symbols —{' '}
            <strong>{results.matched}</strong> matched
            {results.errors?.length > 0 && (
              <span className="error-count"> · {results.errors.length} errors</span>
            )}
          </div>

          {results.matches.length === 0 ? (
            <div className="no-matches">No stocks matched the selected criteria.</div>
          ) : (
            <div className="results-table-wrap">
              <table className="results-table">
                <thead>
                  <tr>
                    <th>Symbol</th>
                    <th>Recommendation</th>
                    <th>RSI</th>
                    <th>MACD</th>
                    <th>EMA200 Trend</th>
                    <th>EMA20/50</th>
                    <th>Price</th>
                    <th>Buy / Sell / Neutral</th>
                  </tr>
                </thead>
                <tbody>
                  {results.matches.map(row => {
                    const ind = row.indicators || {}
                    return (
                      <tr key={row.symbol}>
                        <td className="symbol-cell">
                          <strong>{row.symbol}</strong>
                          <span className="exchange-label">{row.exchange}</span>
                        </td>
                        <td>
                          <RecommendationBadge value={row.recommendation} />
                        </td>
                        <td className={`rsi-cell ${ind.RSI < 30 ? 'oversold' : ind.RSI > 70 ? 'overbought' : ''}`}>
                          {fmt(ind.RSI)}
                        </td>
                        <td>
                          <IndicatorBadge
                            value={ind.macd_bullish}
                            trueLabel="Bullish"
                            falseLabel="Bearish"
                          />
                        </td>
                        <td>
                          <IndicatorBadge
                            value={ind.above_ema200}
                            trueLabel="Above"
                            falseLabel="Below"
                          />
                        </td>
                        <td>
                          <IndicatorBadge
                            value={ind.ema20_above_ema50}
                            trueLabel="Golden"
                            falseLabel="Death"
                          />
                        </td>
                        <td>${fmt(ind.close)}</td>
                        <td className="summary-cell">
                          <span className="buy-count">{row.summary?.buy ?? '—'}</span>
                          {' / '}
                          <span className="sell-count">{row.summary?.sell ?? '—'}</span>
                          {' / '}
                          <span className="neutral-count">{row.summary?.neutral ?? '—'}</span>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}

          {results.errors?.length > 0 && (
            <details className="error-details">
              <summary>{results.errors.length} symbol(s) failed to load</summary>
              <ul>
                {results.errors.map(e => (
                  <li key={e.symbol}><strong>{e.symbol}</strong>: {e.error}</li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}
    </div>
  )
}
