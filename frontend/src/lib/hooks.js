import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from './api'

const usePoll = (key, path, ms, opts = {}) =>
  useQuery({ queryKey: key, queryFn: () => api(path), refetchInterval: ms, ...opts })

export const useHealth = () => usePoll(['health'], '/health', 5000)
export const useAccount = () => usePoll(['account'], '/account/profile', 15000)
export const usePnl = () => usePoll(['pnl'], '/account/pnl', 5000)
export const usePositions = () => usePoll(['positions'], '/positions/', 4000)
export const useOpenOrders = () => usePoll(['orders', 'open'], '/orders/open', 4000)
export const useExecutions = () => usePoll(['orders', 'executions'], '/orders/executions', 15000)
export const useScanner = () => usePoll(['scanner'], '/watchlist/top-trade-rate', 60000)
export const useAlgos = () => usePoll(['algos'], '/algos/', 5000)
export const useAlgoLog = (key, live) =>
  usePoll(['algos', key, 'log'], `/algos/${key}/log?lines=400`, live ? 3000 : false, { enabled: !!key })
export const useQuote = (symbol) =>
  usePoll(['quote', symbol], `/market/quote/${symbol}`, 3000, { enabled: !!symbol, retry: false })

/** Start / stop / stop-and-flatten an algo process. */
export function useAlgoAction() {
  const qc = useQueryClient()
  return useMutation({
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
  return useMutation({
    mutationFn: (arg) => {
      const { path, body } = pathFn(arg)
      return api(path, { method: 'POST', body })
    },
    onSettled: () => {
      for (const key of [['positions'], ['orders'], ['pnl']]) qc.invalidateQueries({ queryKey: key })
    },
  })
}
