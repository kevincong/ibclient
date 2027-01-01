// Scans the watchlist can show. Except top trade rate (what the old list and the
// top-trade-rate algo use), each is filtered like the Scan Recorder
// (backend/backtest/recordings/scans.py CORE: price > $5, average volume > 1M, market cap
// > $1B), so the dashboard shows the lists the algos are tested on.
const CORE = 'price_above=5&avg_volume_above=1000000&market_cap_above_m=1000'

export const SCANS = [
  { key: 'ttr', label: 'Top trade rate', path: '/watchlist/top-trade-rate', note: 'Most trades per minute (RTH only)' },
  {
    key: 'inplay',
    label: 'Stocks in play',
    path: `/watchlist/scan/SCAN_stVolumeVsAvg5min_DESC?${CORE}&filter=${encodeURIComponent('stkTypes=inc:CORP')}`,
    note: "Last 5 minutes' volume vs the name's own average (ORB's scan universe)",
  },
  { key: 'hot', label: 'Hot by volume', path: `/watchlist/scan/HOT_BY_VOLUME?${CORE}`, note: "Today's volume vs average" },
  { key: 'gapup', label: 'Gap up', path: `/watchlist/scan/HIGH_OPEN_GAP?${CORE}`, note: 'Largest gaps up at the open (last session outside RTH)' },
  { key: 'gapdown', label: 'Gap down', path: `/watchlist/scan/LOW_OPEN_GAP?${CORE}`, note: 'Largest gaps down at the open (last session outside RTH)' },
  { key: 'halted', label: 'Halted', path: `/watchlist/scan/HALTED?${CORE}`, note: 'Trading halted now' },
]

export const scanByKey = (key) => SCANS.find((s) => s.key === key) ?? SCANS[0]
