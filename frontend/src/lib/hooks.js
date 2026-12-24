import { useEffect, useRef, useState } from 'react'
import { useMutation, useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from './api'

const usePoll = (key, path, ms, opts = {}) =>
  useQuery({ queryKey: key, queryFn: () => api(path), refetchInterval: ms, ...opts })

export const useHealth = () => usePoll(['health'], '/health', 5000)
export const useAccount = () => usePoll(['account'], '/account/profile', 15000)
export const usePnl = () => usePoll(['pnl'], '/account/pnl', 5000)
export const usePositions = () => usePoll(['positions'], '/positions/', 4000)
export const useOpenOrders = () => usePoll(['orders', 'open'], '/orders/open', 4000)
export const useExecutions = () => usePoll(['orders', 'executions'], '/orders/executions', 15000)
/** The watchlist's scan (an entry of `SCANS`), polled every minute. */
export const useScanner = (scan) => usePoll(['scanner', scan.key], scan.path, 60000, { retry: false })
export const useAlgos = () => usePoll(['algos'], '/algos/', 5000)
export const useAlgoLog = (key, live) =>
  usePoll(['algos', key, 'log'], `/algos/${key}/log?lines=400`, live ? 3000 : false, { enabled: !!key })
/** The Level 2 books the backend already streams (IBKR allows 3) and who reads each. */
export const useDepthActive = (enabled) =>
  usePoll(['depth', 'active'], '/market/depth/active', enabled ? 2000 : false, { enabled, retry: false })
/** One streaming book, read without taking a depth line (`peek`: 404 when it isn't streaming). */
export const useDepthPeek = (symbol, enabled) =>
  usePoll(['depth', 'peek', symbol], `/market/depth/${symbol}?peek=true&num_rows=10`, enabled ? 1000 : false, {
    enabled: enabled && !!symbol,
    retry: false,
  })
export const useQuote = (symbol) =>
  usePoll(['quote', symbol], `/market/quote/${symbol}`, 3000, { enabled: !!symbol, retry: false })

/** Bars for the live chart; reloaded every 20 s (the quote moves the last candle in between). */
export const useHistory = (symbol, interval) =>
  usePoll(
    ['history', symbol, interval.key],
    `/market/history/${symbol}?bar_size=${encodeURIComponent(interval.barSize)}&duration=${encodeURIComponent(interval.duration)}&use_rth=${interval.seconds === null}`,
    interval.seconds === null ? 60000 : 20000,
    { enabled: !!symbol, retry: false, placeholderData: (prev, q) => (q?.queryKey[1] === symbol && q?.queryKey[2] === interval.key ? prev : undefined) },
  )

/** Hedge suggestions (stop, beta hedge) for each `{symbol, position}`:
 * 1 Y of daily bars per symbol on the backend, cached there 10 min. */
export const useHedges = (positions) =>
  useQueries({
    queries: positions.map((p) => ({
      queryKey: ['hedge', p.symbol, p.position],
      queryFn: () => api(`/positions/hedge/${p.symbol}?quantity=${p.position}`),
      staleTime: 300000,
      retry: false,
    })),
    combine: (results) => Object.fromEntries(positions.map((p, i) => [p.symbol, results[i]])),
  })

/** 'dark' | 'light', following the top bar's toggle. */
export function useTheme() {
  const [theme, setTheme] = useState(() => document.documentElement.dataset.theme || 'dark')
  useEffect(() => {
    const on = (e) => setTheme(e.detail)
    window.addEventListener('themechange', on)
    return () => window.removeEventListener('themechange', on)
  }, [])
  return theme
}

/** `value`, once it has stopped changing for `ms` (don't query on every click). */
export function useDebounced(value, ms = 600) {
  const [settled, setSettled] = useState(value)
  useEffect(() => {
    const t = setTimeout(() => setSettled(value), ms)
    return () => clearTimeout(t)
  }, [value, ms])
  return settled
}

// --- options ---
// The regime costs two IB history requests (the backend caches it 10 min),
// so it's fetched for a settled symbol only and never retried in a loop.
export const useOptionCatalog = () =>
  useQuery({ queryKey: ['options', 'catalog'], queryFn: () => api('/options/strategies'), staleTime: Infinity })
export const useOptionRegime = (symbol) =>
  useQuery({
    queryKey: ['options', 'regime', symbol],
    queryFn: () => api(`/options/regime/${symbol}`),
    enabled: !!symbol,
    staleTime: 600000,
    refetchInterval: 600000,
    retry: false,
  })
export const useOptionChain = (symbol, enabled = true) =>
  useQuery({
    queryKey: ['options', 'chain', symbol],
    queryFn: () => api(`/options/chain/${symbol}`),
    enabled: !!symbol && enabled,
    staleTime: 3600000,
    retry: false,
  })
export const useOptionQuotes = (symbol, expiry, enabled = true) =>
  usePoll(['options', 'quotes', symbol, expiry], `/options/quotes/${symbol}?expiry=${expiry}&around=8`, 15000, {
    enabled: !!symbol && !!expiry && enabled,
    retry: false,
  })

/** Price a strategy or explicit legs without placing anything. */
export const useOptionPreview = () => useMutation({ mutationFn: ({ path, body }) => api(path, { method: 'POST', body }) })

/** A mutation that ignores a repeat of a request still under way. A button's `loading` comes a render
 * after the click, so a double click could send an order twice. Other requests still go at once. */
function useOnceMutation({ onSettled, ...options }) {
  const underWay = useRef(new Set())
  const id = (arg) => JSON.stringify(arg ?? null)
  const mutation = useMutation({
    ...options,
    onSettled: (data, error, arg) => {
      underWay.current.delete(id(arg))
      onSettled?.()
    },
  })
  const mutate = (arg, callbacks) => {
    if (underWay.current.has(id(arg))) return
    underWay.current.add(id(arg))
    mutation.mutate(arg, callbacks)
  }
  return { ...mutation, mutate }
}

/** Start / stop / stop-and-flatten an algo process. */
export function useAlgoAction() {
  const qc = useQueryClient()
  return useOnceMutation({
    mutationFn: ({ key, action, sessions }) =>
      api(action === 'start' ? `/algos/${key}/start` : `/algos/${key}/stop${action === 'flatten' ? '?flatten=true' : ''}`, {
        method: 'POST',
        body: action === 'start' && sessions ? { sessions } : undefined,
      }),
    onSettled: () => {
      for (const key of [['algos'], ['positions'], ['orders']]) qc.invalidateQueries({ queryKey: key })
    },
  })
}

/** POST mutation that refreshes trading state (positions/orders/P&L) afterwards. */
export function useTradeAction(pathFn) {
  const qc = useQueryClient()
  return useOnceMutation({
    mutationFn: (arg) => {
      const { path, body } = pathFn(arg)
      return api(path, { method: 'POST', body })
    },
    onSettled: () => {
      for (const key of [['positions'], ['orders'], ['pnl']]) qc.invalidateQueries({ queryKey: key })
    },
  })
}

// --- backtests ---
/** Paper scorecard from the fills saved after each close (`day` null = the latest saved day). */
export const useScorecard = (day) =>
  usePoll(['backtests', 'scorecard', day], `/backtests/scorecard${day ? `?day=${day}` : ''}`, 300000)
/** What the trading agents read and decided (`day` null = the last day with any). */
export const useAgentDecisions = (day) =>
  usePoll(['agents', 'decisions', day], `/agents/decisions${day ? `?day=${day}` : ''}`, 30000, { placeholderData: (shown) => shown })
// Result folders on disk; polled fast only while one is running.
export const useBacktests = () =>
  useQuery({
    queryKey: ['backtests', 'list'],
    queryFn: () => api('/backtests/'),
    refetchInterval: (q) => (q.state.data?.runs?.some((r) => r.status === 'running') ? 2000 : 20000),
  })
export const useBacktest = (id) =>
  useQuery({
    queryKey: ['backtests', 'run', id],
    queryFn: () => api(`/backtests/${id}`),
    enabled: !!id,
    refetchInterval: (q) => (q.state.data?.status === 'running' ? 2000 : false),
    retry: false,
  })
/** The backtest data's bars for a symbol between two epoch-ms instants. */
export const useBacktestBars = (symbol, startMs, endMs) =>
  useQuery({
    queryKey: ['backtests', 'bars', symbol, startMs, endMs],
    queryFn: () =>
      api(`/backtests/bars/${symbol}?start=${new Date(startMs).toISOString()}&end=${new Date(endMs).toISOString()}`),
    enabled: !!symbol && !!startMs,
    staleTime: Infinity,
    retry: false,
  })
/** Start (`body`), stop or delete (`id`) a backtest. */
export function useBacktestAction() {
  const qc = useQueryClient()
  return useOnceMutation({
    mutationFn: ({ action, id, body }) =>
      action === 'start'
        ? api('/backtests/run', { method: 'POST', body })
        : api(`/backtests/${id}${action === 'stop' ? '/stop' : ''}`, { method: action === 'stop' ? 'POST' : 'DELETE' }),
    onSettled: () => qc.invalidateQueries({ queryKey: ['backtests'] }),
  })
}
