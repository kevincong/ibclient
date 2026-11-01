import { useEffect, useId, useRef, useState } from 'react'

let scriptPromise = null

function loadTradingView() {
  if (window.TradingView) return Promise.resolve()
  scriptPromise ??= new Promise((resolve, reject) => {
    const script = document.createElement('script')
    script.src = 'https://s3.tradingview.com/tv.js'
    script.async = true
    script.onload = resolve
    script.onerror = () => {
      scriptPromise = null
      reject(new Error('TradingView failed to load'))
    }
    document.head.appendChild(script)
  })
  return scriptPromise
}

function useTheme() {
  const [theme, setTheme] = useState(() => document.documentElement.dataset.theme || 'dark')
  useEffect(() => {
    const on = (e) => setTheme(e.detail)
    window.addEventListener('themechange', on)
    return () => window.removeEventListener('themechange', on)
  }, [])
  return theme
}

/** One TradingView advanced chart; rebuilt when the symbol or theme changes. */
export default function TradingViewWidget({ symbol }) {
  const id = `tv_${useId().replace(/[^a-zA-Z0-9]/g, '')}`
  const ref = useRef(null)
  const theme = useTheme()
  const [error, setError] = useState(null)

  useEffect(() => {
    let cancelled = false
    loadTradingView()
      .then(() => {
        if (cancelled || !ref.current) return
        setError(null)
        ref.current.innerHTML = ''
        const dark = theme === 'dark'
        new window.TradingView.widget({
          container_id: id,
          autosize: true,
          symbol,
          interval: '1',
          timezone: 'America/New_York',
          theme: dark ? 'dark' : 'light',
          style: '1',
          locale: 'en',
          backgroundColor: dark ? '#1a1a19' : '#fcfcfb',
          gridColor: dark ? 'rgba(240,239,236,0.06)' : 'rgba(11,11,11,0.06)',
          hide_side_toolbar: false,
          allow_symbol_change: false,
          enable_publishing: false,
          studies: ['VWAP@tv-basicstudies', 'Volume@tv-basicstudies'],
        })
      })
      .catch((e) => !cancelled && setError(e.message))
    return () => {
      cancelled = true
    }
  }, [symbol, theme, id])

  return (
    <div className="absolute inset-0">
      <div id={id} ref={ref} className="absolute inset-0" />
      {error && <div className="absolute inset-0 grid place-items-center text-sm text-ink-3">{error}</div>}
    </div>
  )
}
