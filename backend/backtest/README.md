# Backtesting

Runs the **unmodified algo code** against a simulated backend on simulated
time. The algos are HTTP clients of the backend, so the backtester only
replaces what is on the other end of `BackendClient`: quotes, depth, history,
the scanner, positions, orders and executions. A trading day replays in about
a second.

```bash
cd backend

# 1. Get bars (needs the backend running and connected to TWS)
python -m backtest fetch --scanner --days 20            # today's scanner names
python -m backtest fetch --symbols SPY,QQQ,NVDA --days 20
python -m backtest info

# 2. One backtest
python -m backtest run top_trade_rate
python -m backtest run top_trade_rate --from 2026-11-02 --to 2026-11-13 \
    --set STOP_VOL_MULT=2.0 --set sim.edge=0.2

# 3. A parameter grid, ranked by net P&L
python -m backtest sweep top_trade_rate \
    --grid STOP_VOL_MULT=1.0,1.5,2.0,2.5 --grid BREAKEVEN_FRACTION=0.4,0.5,0.7 \
    --grid sim.edge=0,0.1,0.2
```

No IB at hand? `python -m backtest gen --symbols AAA,BBB,CCC --days 5` writes
made-up bars so the commands above can be tried (not for tuning anything).

Results go to `backtest/results/<run>/`: `summary.json`, `trades.csv` (the
broker's round trips), `journal.csv` (the algo's own trade journal — for top
trade rate: R multiple, MFE/MAE, entry imbalance) and each day's `algo.log`.
A sweep writes `sweep.csv` / `sweep.json`. Data lives in `backtest/data/`.
Both folders are git-ignored.

The dashboard's **Backtests** panel shows these folders (stats, equity curve,
daily P&L, breakdowns, each trade on its bars; sweeps as a ranked table) and
can start a run or a sweep itself: it launches this same command with
`--out`, and adds `meta.json` (what was asked) and `console.log` to the
folder. API: `/backtests/*` (`app/services/backtest_service.py`).

## What is real and what is modelled

| Layer | Source |
|---|---|
| 1-minute bars: open, high, low, close, volume | **Real** (IB history via the backend) |
| Per-second last price, bid and ask | **Modelled**: a path through each bar that starts at its open, touches its high and low and ends at its close; spread = `spread_bps` + `spread_vol_k` x the bar's range |
| Level 2 book | **Modelled**: levels a tick apart, sized off the day's volume, skewed by an imbalance process |
| Scanner | **Stand-in**: the day's symbols ranked by dollar volume over the last 5 minutes |

The book is the weak link, and one number decides how much it is worth:
**`sim.edge`**, the assumed correlation between book imbalance and the price
move over the next `sim.edge_horizon` seconds (default 0.1 over 60 s). Bars
cannot tell us this. So:

- **Trust** what plays out against real prices: stop width, trailing and
  take-profit levels, time stops, sizing, fees, cooldowns, position caps,
  session rules. These are tuned against real paths (at 1-minute fidelity).
- **Don't trust** entry-threshold tuning for the book-driven algos (top trade
  rate's `ENTER_IMBALANCE`, order flow imbalance) beyond "how does it behave
  if the book has this much edge". Always sweep `sim.edge` (include 0, where
  entries are effectively random) and prefer settings that hold up across it.
- Anything that depends on moves *inside* a minute (a stop a few cents away,
  a scalp target) is exposed to the modelled path, not the real one.

The scanner universe is whatever symbols you fetched. Fetching today's active
names and backtesting them over past weeks selects names that are hot *now*.
`fetch --scanner` saves that day's real scanner list
(`data/scanner/<date>.json`), and a backtest of that day uses it — run it
daily (e.g. from cron while the backend is up) to build an honest universe.

## Overrides

`--set` (one value) and `--grid` (comma-separated values) take three kinds of
name:

| Form | Meaning | Example |
|---|---|---|
| `NAME=value` | a constant of the algo module | `STOP_VOL_MULT=2.0`, `TRAIL_TIERS=[(1.0,0.5),(2.0,1.0)]` |
| `sim.NAME=value` | a simulation parameter (`synth.SimParams`) | `sim.edge=0.2`, `sim.latency=1.0` |
| `env.NAME=value` | an environment variable read when the algo module is imported | `env.TTR_SESSIONS=RTH,EXT` |

An unknown constant is an error (with a "did you mean"). Constants computed
from other constants at import time don't follow an override; set them too.

Simulation parameters:

| Name | Default | |
|---|---|---|
| `seed` | 1 | everything is deterministic per seed |
| `edge`, `edge_horizon` | 0.1, 60 | see above |
| `imb_sigma`, `imb_rho` | 0.35, 0.9 | spread and per-second persistence of the imbalance |
| `level_noise`, `depth_scale` | 0.25, 1.0 | per-level size noise; multiplies all sizes |
| `spread_bps`, `spread_vol_k` | 1.5, 0.05 | quoted spread model |
| `latency` | 0.3 | seconds from an order request to its arrival |
| `passive_fill` | `through` | resting limits fill when the touch crosses them; `touch`: when the last price reaches them (optimistic) |
| `fee_per_share`, `fee_min`, `fee_max_pct` | 0.005, 1.0, 0.01 | IBKR Pro fixed commissions, per order |
| `portfolio_refresh` | 60 | seconds between `/positions/` price updates (IB's portfolio prices lag; top trade rate manages exits off them) |

## Order simulation

Orders are evaluated once per simulated second (`broker.py`):

- A limit takes liquidity from the book on arrival, level by level up to its
  price; the rest rests and fills at its limit once the touch crosses it.
- Stops and trailing stops trigger on the last price, then fill as market
  orders against the book. IB's adjustable stop (`stop_adjust_*`) moves the
  stop or converts it to a $-trail at the trigger.
- Bracket children go live when the parent fills; OCA groups cancel (type 1)
  or reduce (types 2/3) the others on a fill.
- Orders without `outside_rth` work only in the regular session; DAY orders
  are cancelled when the date changes; `wait_fill` waits up to 20 s.
- Request bodies are validated with the backend's own pydantic models.

Not modelled: queue position, market impact beyond the visible levels, short
availability and borrow fees, margin, IB rejections, regulatory fees, halts.

## Algos

| Key | Runs as | Data needed |
|---|---|---|
| `top_trade_rate`, `orb`, `vwap_reversion`, `order_flow_imbalance` | one run per day, in parallel | 1-minute RTH bars |
| `soxl_soxs` | one continuous run | `fetch --ext` (it trades extended hours) and `--hours 04:00-20:00` |
| `pairs_stat_arb`, `etf_dual_momentum` | one continuous run | 1-minute bars plus `fetch --daily "2 Y"` for their lookbacks |

`news_sentiment` (no news archive) and `option_regime` (no historical option
chains) are not supported. `--hours` sets the simulated clock per day (default
`09:25-16:05`); `--continuous` forces a single run across days.

## How it fits together

- `vclock.py` — an asyncio loop whose clock jumps to the next timer, wired
  into `app.core.clock` (which `now_ny()` and the algos' timers read).
- `data.py` — bar files. `fetch.py` — pulls them from the backend (paging
  back with `GET /market/history?end=`), or generates fake ones.
- `synth.py` — the market model. `broker.py` — orders, fills, positions.
- `server.py` — the backend's REST surface over those two (`SimHTTP` replaces
  `BackendClient.http`).
- `runner.py` — runs an algo for a window; workers are fresh processes.
  The algo's ledger / journal / open-trade files go to a temp folder per run,
  never `backend/algo/logs/`.
- `report.py` — statistics. Tests: `tests/test_backtest.py`.

## Getting closer to reality

The model's knobs can be calibrated instead of guessed: compare a backtest of
a day the live algo traded with that day's `top_trade_rate_journal.csv`
(trade count, fill prices, R multiples) and adjust `sim.*` until they agree.
Real historical depth (e.g. Databento MBP-10) or a recorder of the live IB
depth feed could later replace the modelled book behind the same
`MarketSim.book()` call.
