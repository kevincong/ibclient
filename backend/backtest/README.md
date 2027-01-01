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
# `fetch` pages back 5 trading days a request, holding the pages in memory and
# saving them 20 at a time (each save rewrites the symbol's file). IB sometimes answers a page with
# no bars (an end on a holiday): the page is asked again twice, then its end
# steps back a week (up to 3 times) before the symbol is given up, and each step
# is printed. An error (e.g. a 504: IB's history farm didn't answer) asked again
# twice stops the symbol at that page instead, printed with "stopped at" and the
# arguments that resume it (`--symbols X --end YYYY-MM-DD --days N`: `--end` starts
# the walk on that day instead of now); the fetch then lists what is INCOMPLETE and
# exits 1. With --quotes a page's BID_ASK request that fails is asked again twice too; one
# that still fails leaves that page without quotes, listed as INCOMPLETE with the arguments
# that refill it (`--symbols X --end YYYY-MM-DD --days 5 --quotes`). Still check `info`'s
# first dates after a long fetch.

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
A sweep writes `sweep.csv` / `sweep.json`. Both json files carry `settings`: every
simulation parameter as it ran (defaults included, e.g. `sim.edge`, `sim.latency`), the
commission plan billed and the one the algo's cost logic assumed (`fees`; on Tiered every
fill is billed as taking liquidity), how many symbols had real quotes (`1min_bidask/`) vs
modelled spreads, the books (recorded folder or synthetic) and the scans folder; a sweep's
`grid` names the parameters its rows vary. Data lives in `backtest/data/`.
Both folders are git-ignored.

The dashboard's **Backtests** panel shows these folders (stats, equity curve,
daily P&L, breakdowns, each trade on its bars; sweeps as a ranked table) and
can start a run or a sweep itself: it launches this same command with
`--out`, and adds `meta.json` (what was asked) and `console.log` to the
folder. API: `/backtests/*` (`app/services/algos/backtest_service.py`).

## Where the code is

`sim/` the simulated backend and the runner; `recordings/` reading what the recorders saved; `sources/` data
from outside (IB bars and news, SEC, FINRA, futures); `daily/` strategies on daily closes; `performance/`
scorecard, reconcile, exits and execution quality. `bars.py`, `book.py`, `columnar.py`, `datasets.py`,
`offsite.py`, `redact.py` and `__main__.py` stay at the top.

## What is real and what is modelled

| Layer | Source |
|---|---|
| 1-minute bars: open, high, low, close, volume | **Real** (IB history via the backend) |
| Per-second last price, bid and ask | **Modelled**: a path through each bar that starts at its open, touches its high and low and ends at its close; spread = `spread_bps` + `spread_vol_k` x the bar's range + `spread_liq_k` x √($1M / the day's dollar volume per minute) (fitted to real NBBO quotes); the quote holds still while the last price stays near its middle (`quote_hold` scales how near, for names that aren't tick-constrained) |
| Quoted spread per minute | **Real** where `data/1min_bidask/` has the minute (`fetch --quotes`: IB's average bid and ask), else the model above |
| Level 2 book | **Modelled**: levels a tick apart, sized off the day's volume, skewed by an imbalance process |
| Top-trade-rate screener | **Real**, minute by minute, on days with a `TOP_TRADE_RATE` recording (Scan Recorder); else a **stand-in**: the day's symbols ranked by dollar volume over the last 5 minutes (the run prints a warning) |

The book is the weak link, and one number decides how much it is worth:
**`sim.edge`**, the assumed correlation between book imbalance and the price
move over the next `sim.edge_horizon` seconds (default 0.1 over 60 s). Bars
cannot tell us this. So:

- **Trust** what plays out against real prices: stop width, trailing and
  take-profit levels, time stops, sizing, fees, cooldowns, position caps,
  session rules. These are tuned against real paths (at 1-minute fidelity).
- **Don't trust** entry-threshold tuning for the book-driven algos (top trade
  rate's `ENTER_IMBALANCE`, order flow's old rule) beyond "how does it behave
  if the book has this much edge". Always sweep `sim.edge` (include 0, where
  entries are effectively random) and prefer settings that hold up across it.
- Anything that depends on moves *inside* a minute (a stop a few cents away,
  a scalp target) is exposed to the modelled path, not the real one.

- The spread model is only a stand-in: against 40 days of real quotes
  (10 symbols) it was off by more than 25% in 23 of 30 symbol-windows: 4x too
  wide on SPY / QQQ in regular hours, 2-10x too narrow on most stocks outside
  them. Fetch with `--quotes` (`--set sim.real_spreads=0` goes back to the
  model; `sim.spread_bps` adds to the real spread as a stress).
- One run is one random path. SOXL/SOXS (its old momentum rule) over 20 days came out between -$232 and
  -$751 on three `sim.seed` values alone: compare settings over several seeds.

On a recorded day the simulator serves the latest list known at that second;
none in the last 2.5 minutes (recorder or IB down) is an empty list, never an
old one, and names without bars are left out (the run prints how many had
bars). Fetch them after the close: `fetch --scans DAY --scan-codes
TOP_TRADE_RATE --ext --quotes --data backtest/data/ttr_dyn`.

Elsewhere the scanner universe is whatever symbols you fetched. Fetching today's active
names and backtesting them over past weeks selects names that are hot *now*.
`fetch --scanner` saves that day's real scanner list
(`data/scanner/<date>.json`), and a backtest of that day uses it — run it
daily (e.g. from cron while the backend is up) to build an honest universe.
The book recorder (below) also adds every top-trade-rate name it sees during
the session to that file, so each recorded day gets its real universe.

### Split-adjusted history

IB adjusts past bars for every later split. A fund that has reverse-split since
reads at many times the price it traded at (SOXS in 2024-25: $626-$10,594
instead of $3-$53), so whole-share sizes, per-share fees and tick-sized spreads
are wrong. Put the splits in the data folder's `splits.json` (ex-date, new
shares per old share):

**Splits IB got wrong.** Daily bars of GOOG, IJR, OKE, SCHX and VFC carry one split left out or applied twice
(`backtest.bars.FAULTS`, found 2026-12-28). It is repaired on read, only while the data still has the jump; the files
keep IB's prices. `daily` and `fetch` report other split-sized jumps: check them before trusting a result.

```json
{"SOXS": [["2026-03-05", 0.05], ["2026-07-15", 0.1]]}
```

Splits after a symbol's last 1-minute bar are undone by one constant factor on
all its bars (daily ones too; volume by the inverse). A split inside the data
stays adjusted. The CSVs always keep IB's prices. Every run prints the gross P&L
and the fees in bp of notional, and warns when a symbol's median trade is under
5 shares.

The splits are in the bars themselves (`sources/splits.py`): IB divides the volumes by
what it multiplies the prices with, and real volumes are whole shares.

```bash
python -m backtest splits --data backtest/data/soxl_y0           # what the bars say, next to splits.json
python -m backtest splits --data ... --symbols SOXS --write      # adds what splits.json lacks
```

A split after the data's last bar is written with the day after that bar, since
its real day isn't in the data. Spin-offs and odd ratios show as "no whole factor".

**A price filter on adjusted bars looks into the future.** LCID reads $33 in
March 2024 and passes "price >= $5"; it traded at $3.30 and reads $33 only because
it fell far enough to need a 1-for-10 in 2025. Such a filter fills a universe with
later losers and flatters every rule that sells short. Divide by
`splits.factors(volumes)` first.

## Overrides

`--set` (one value) and `--grid` (comma-separated values) take three kinds of
name:

| Form | Meaning | Example |
|---|---|---|
| `NAME=value` | a constant of the algo module | `STOP_VOL_MULT=2.0`, `TRAIL_TIERS=[(1.0,0.5),(2.0,1.0)]` |
| `sim.NAME=value` | a simulation parameter (`synth.SimParams`) | `sim.edge=0.2`, `sim.latency=1.0` |
| `env.NAME=value` | an environment variable read when the algo module is imported; `env.IB_PRICING` sets the plan the algo's own cost logic assumes (fee gates, break-even stops) and, without `sim.fee_plan`, the simulated bill | `env.TTR_SESSIONS=RTH,EXT`, `env.IB_PRICING=tiered` |

An unknown constant is an error (with a "did you mean"). Constants computed
from other constants at import time don't follow an override; set them too.

Simulation parameters:

| Name | Default | |
|---|---|---|
| `seed` | 1 | everything is deterministic per seed |
| `edge`, `edge_horizon` | 0.1, 60 | see above |
| `imb_sigma`, `imb_rho` | 0.25, 0.85 | spread of the imbalance and per-second persistence of its fast noise |
| `imb_slow`, `imb_slow_rho` | 0.15, 0.9999 | share of the noise that is a slow, standing lean, and its per-second persistence |
| `imb_tick_bps` | 6 | a stock is fully "tick-constrained" when its tick is this many bps of its price; the `*_tick` values below apply in proportion |
| `imb_rho_tick`, `imb_slow_tick`, `level_noise_tick` | 0.93, 0.6, 0.15 | for tick-constrained stocks: smoother fast noise, this much more standing lean, less per-level size noise |
| `quote_hold` | 1.0 | how far the last may wander from the standing quote's middle before it re-centres, x max(half a tick, a quarter of the spread); unconstrained names only (1.0 fits penny-wide names; calibrate 11-23/24 prefers 0.25: mid moves in 50% of seconds vs 47% real, 26% at 1.0) |
| `path_wiggle` | 0.1 | amplitude of the per-second path's wiggle between a bar's open, high, low and close, x the bar's range, for names that aren't tick-constrained (those keep 0.1); the path stays inside the bar |
| `level_noise`, `depth_scale` | 0.25, 1.0 | per-level size noise; multiplies all sizes |
| `spread_bps`, `spread_vol_k`, `spread_liq_k` | 0, 0.10, 3.0 | quoted spread model, fitted 2026-11-17 to 10,578 real quotes on 296 symbols (median 6.6 bps vs 7.2 real; the old 1.5 + 0.05 x range gave 3.9). `sim.spread_bps=1.5 sim.spread_vol_k=0.05 sim.spread_liq_k=0` reproduces the old model |
| `latency` | 0.3 | seconds from an order request to its arrival |
| `passive_fill` | `through` | resting limits fill when the touch crosses them; `touch`: when the last price reaches them (optimistic) |
| `ssr` | `0` | SEC Rule 201: once a stock trades 10% under the prior close in the regular session (and all the next day), a sell that opens or adds to a short is re-priced a tick above the bid and rests. Off until the 12-03 / 12-04 judges have run (they use this simulator as frozen); live, 22 of 46 short entries 11-24..27 were under it, filling at the ask side |
| `fee_per_share`, `fee_min`, `fee_max_pct` | 0.005, 1.0, 0.01 | IBKR Pro fixed commissions, per order |
| `mode` | `paper_trading` | the account the simulated `/health` reports (`live_trading` turns on rules for live accounts only, e.g. top trade rate's daily loss limit). Before 2026-12-03 `/health` was served inside the `{success, data}` envelope the real one doesn't have, so the algos read no mode and top trade rate applied its loss limit in every backtest |
| `fail` | 0 | the share of requests that get no answer: 503, or the backend can't be reached; often a few of a kind in a row. For testing an algo, not for results |
| `restarts` | 0 | how often the algo is stopped and started again at a random moment, its state files kept |
| `portfolio_refresh` | 60 | seconds between `/positions/` price updates (IB's portfolio prices lag; top trade rate manages exits off them) |

## Order simulation

Orders are evaluated once per simulated second (`sim/broker.py`):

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
| `top_trade_rate`, `orb`, `vwap_reversion`, `gap_continuation`, `order_flow_imbalance` | one run per day, in parallel | 1-minute RTH bars (`gap_continuation` reads the previous days for its gap and ATR) |
| `soxl_soxs` | one continuous run | SOXL, SOXS and QQQ 1-minute bars (`fetch --ext`: its stop works in extended hours) with `--hours 04:00-20:00`, plus QQQ `fetch --daily "1 M"` or more for the days before the first; its old rule: `--set env.SOXL_RULE=momentum` |
| `pairs_stat_arb`, `etf_dual_momentum`, `rsi_pullback`, `month_end_treasury`, `low_close_rebound` | one continuous run | 1-minute bars plus `fetch --daily "2 Y"` for their lookbacks (`low_close_rebound`, `pairs_stat_arb`: also `fetch --daily "2 Y" --index VIX`) |

Daily bars are IB TRADES bars, which leave dividends out (a T-bill ETF such
as BIL looks flat, so a "beat T-bills" hurdle becomes "beat 0%"). `fetch
--daily ... --adjusted` saves dividend-adjusted bars instead (total return;
`/market/history?adjusted=true`). Keep them in their own `--data` folder: the
simulator serves whatever daily bars the folder holds, and intraday fills still
use the unadjusted 1-minute bars.

IB answers a daily request reaching back before a symbol's history starts (a
new listing) with no bars at all. `fetch --daily` then asks again over 6 M, 3 M,
1 M and 2 W (the spans shorter than the one asked) and says so; a backend error
is not retried that way.

`option_regime` (no historical option chains) is not supported; `research/judges/option_regime_judge.py` judges it on
modelled option prices.
`news_sentiment` runs on the headline archive (see News headlines below). `--hours` sets the simulated clock per day (default
`09:25-16:05`); `--continuous` forces a single run across days. A continuous
run (also every multi-day algo) uses `--hours` only for the first day's start
and the last day's end: in between, the clock runs through the nights and the
algo trades whenever the data has bars. So `--hours 09:30-16:00` on bars
fetched with `--ext` still trades extended hours; for a regular-hours-only
run use RTH-only bars (the default `fetch`), where the algo gets no prices
outside the session (every earlier `soxl_soxs` run on RTH bars traded only
09:30-16:00). The CLI prints this as a note on continuous runs.

## Daily strategies

`python -m backtest daily` (`daily/engine.py`, strategies in `daily/strategies.py`)
tests strategies that hold for days to months on daily closes only, years
in under a second. A strategy is a function of a `Context` (closes, returns
and volatility up to today, never later) that returns target weights. The
engine holds them close to close, lets them drift with prices, charges
`--cost-bps` on the traded weight, and parks idle weight in `--cash`
(default BIL). It prints CAGR, volatility, Sharpe over cash, max drawdown
and turnover next to baselines (`--vs`, default SPY buy-and-hold and a
monthly-rebalanced 60/40 SPY/AGG), for the whole run and, with `--split`,
before and after the split date (tune / judge).

```bash
python -m backtest fetch --data backtest/data/xasset --days 1 --daily "15 Y" --adjusted \
    --symbols SPY,EFA,EEM,IEF,TLT,GLD,DBC,VNQ,AGG,BIL
python -m backtest daily tsmom --data backtest/data/xasset --from 2012-12-03 --split 2019-07-01
python -m backtest daily dual_momentum --schedule daily --set risk=SPY,EFA --vs hold:SPY
```

Built in: `tsmom` (time-series momentum, long/flat, inverse-vol),
`dual_momentum` (the rule of `etf_dual_momentum_algo.py`), `hold:SYM`,
`mix:SYM=W,...`. Add a factory to `STRATEGIES` for a new idea. Use adjusted
daily bars, because TRADES bars leave dividends out. History before `--from`
is the strategy's warm-up. It doesn't model intraday fills: it's for
deciding whether an idea is worth building as an algo, which the minute
backtester then checks.

### Index signals (VIX and friends)

`fetch --index VIX,VIX3M,VIX9D --daily "20 Y"` saves daily closes of CBOE
indexes (`/market/history?index=CBOE`; `--index-exchange` for others) next
to the ETFs, so a strategy can read them like any symbol and never trade
them. IB serves VIX from 2006, VIX3M from 2009-08, VIX9D from 2018. Index
closes print at 16:15, after the close a strategy trades at, so read them
lagged one session (`strategies._before_today`). VIX can double in a
day (2018-02-05 x2.16), which the suspect-move check flags as a "move":
don't `--drop-suspect` a VIX run, it would blank the signal on its biggest days.

```bash
python -m backtest fetch --data backtest/data/vix --days 0 --daily "20 Y" --adjusted --symbols SPY,BIL,AGG
python -m backtest fetch --data backtest/data/vix --daily "20 Y" --index VIX,VIX3M,VIX9D
python -m backtest daily vix_term --data backtest/data/vix --schedule daily --split 2019-07-01 \
    --set threshold=1.05 --set days=3 --vs hold:SPY
python -m backtest daily vol_managed --data backtest/data/vix --schedule daily --set target=15
```

`vix_term`: hold `asset` (SPY) while the `days`-session mean of VIX/VIX3M up
to yesterday is below `threshold`, else `safe` (BIL; also before VIX3M
exists). `vol_managed`: SPY weight min(1, `target` / yesterday's VIX), the
rest BIL. On 2011-12..2026-11 they reproduce the 2026-11-20 scratch test
(term 1.00/1 day Sharpe 0.78 / 0.54 vs SPY 1.06 / 0.65 before / after
2019-07; vol-managed 15: 0.97 / 0.63).

A held symbol without a price that day (or the day before) earns 0 that day: bars that start
later than the run, a missing bar, a bar `--drop-suspect` blanked. The run prints a warning per
strategy and symbol with the day count and span (`warning: dual_momentum: held IEF on 408 day(s)
without a price (2008-07-03..2016-06-28)`; `--json` gets them as `unpriced`), so a flat stretch
never passes for the asset's return. Fetch the bars, or start the run where they start.

### Factor exposure (`--factors`)

Is a daily strategy's return more than known factor exposure? `--factors` regresses each strategy's
daily excess return (return - rf) on the Fama-French five factors plus momentum
(`backtest/data/ff_factors`, Kenneth R. French Data Library; `factors.py`), per period of the run:

    python -m backtest daily dual_momentum --data backtest/data/dm_adj --schedule daily \
        --split 2017-01-01 --vs hold:SPY --vs hold:IEF --factors

It prints alpha per year with its Newey-West t (5 lags: a strategy that holds for weeks has
autocorrelated daily returns, which inflates the plain t), each factor's beta (t) and R^2, and how
many of the period's days the factor file covers: the library is updated monthly, so the last
weeks of a run have no factors and are left out. `--json` also gets the numbers. A strategy whose
alpha t stays near 0 earns its return from the betas (`hold:SPY` reads beta 1, alpha ~0, R^2 0.99).

### Point-in-time universe (`--universe`)

A stock list picked today (today's large caps) holds the later winners and
none of the companies that dropped out, so equal-weighting it looks great
and any cross-sectional rule is skewed toward what the winners had in
common. `--universe CSV` (`sources/universe.py`) gives the strategy the index as it
was: `ctx.members` is that day's members with a bar that day, and
`ew:members` is the matching baseline (equal weight across them, monthly).
The CSV has `date,tickers` rows (members on that date, comma-joined;
`BRK.B` becomes IB's `BRK B`); between rows the latest earlier row applies.

The S&P 500 file comes from [fja05680/sp500](https://github.com/fja05680/sp500)
(MIT; 1996-2019 from Andreas Clenow's *Trading Evolved*, Norgate data;
maintained by hand since). It isn't in git: download
`S&P 500 Historical Components & Changes (Updated).csv` pinned to a commit
into `backtest/data/sp500/components.csv`, note the commit, and store it as Parquet
(`python -c 'from backtest import columnar; columnar.convert_in_place("backtest/data/sp500/components.csv")'`
from `backend/`: data is read from Parquet only; `--universe` keeps the `.csv` name). Use 2001
onwards (the first years list only ~487 names), and expect the last
snapshot to lag the index by weeks to months.

```bash
python -m backtest fetch --data backtest/data/sp500px --days 0 --daily "15 Y" --adjusted \
    --symbols <every member IB knows>,SPY,BIL
python -m backtest daily ew:members --data backtest/data/sp500px \
    --universe backtest/data/sp500/components.csv --vs hold:SPY --split 2019-07-01
```

Survivorship remains: IB has no history for delisted stocks (acquired,
bankrupt), so those members are missing. The run prints the share of the
index that had a bar at each rebalance (min / median / last); report it
with any result.

Tickers are as of each date and some get reused: IB then serves the current
holder's bars for the old company's years in the index. The run warns of members
that traded under $3M a day (median) while in the index, and `--drop-suspect`
leaves them out. On `sp500px` these are PARA (Parabolic Technologies, not
Paramount), BBT (Beacon Financial, not BB&T), CCU (a brewer, not Clear
Channel), CPWR (Ocean Thermal Energy, not Compuware) and SUN (Sunoco LP, not
Sunoco Inc), at most $2.0M a day; the thinnest real member trades $6.6M.
Another company that trades more than the $3M isn't caught.

Every `daily` run (members only with `--universe`) and every `fetch --daily`
warns about closes that move above x2 or below x0.4 in a day, labelled by
`daily.classify_move`:
- `glitch`: one bad bar, back near the previous close the next day (or the
  bar after one). CMCSA 2017-02-17 sits at half price in IB's TRADES and
  ADJUSTED_LAST bars alike.
- `split`: a step by a whole split ratio (x2, x3, x4 ... within 3%) that
  stays, e.g. VFC's 4:1 on 2013-12-23 left unadjusted, GOOG x2 on
  2014-04-03 (the class C share split).
- `move`: neither, e.g. real news (MRNA 2026-08-19 x2.77) or a reused ticker.

The labels are hints: a real x2 day can look like a split (GME 2021-02-24
x2.04). `--drop-suspect` blanks every flagged bar, which handles all three:
a daily return needs both bars, and every signal window spanning the jump
contains the blank. On `sp500px` the 4 member moves are CMCSA (glitch), GOOG
and VFC (split) and MRNA (move); 71 more fall outside membership (reused
tickers such as STI, CPWR, SBNY after its failure).

Checked against real funds (2012-12..2026-08, 620 of 800 members priced,
median coverage 85%): `ew:members` vs RSP (equal-weight S&P 500 ETF)
daily correlation 0.996, tracking error 1.5%/y, +0.9%/y ahead (RSP's fee
and the survivorship that remains); a low-vol N100 / 252-day, inverse-vol,
quarterly strategy vs SPLV: 0.993, 1.7%/y, +0.5%/y.

## Futures daily history (`sources/futures_data.py`)

`python -m backtest fetch --futures MES,MGC,10Y` asks the running backend for every contract of the
months each market holds (`app/core/market/futures.py`), the expired ones IB still lists included (about two
years back), and writes `backtest/data/futures/<ROOT>/`: `contracts.json` (every contract seen, also
after IB stops listing it), `<LOCAL>.parquet` per contract (daily bars with volume: IB pads the days
before a contract traded with flat zero-volume bars) and `continuous.parquet`. A contract is
fetched until one run after its expiry, and new bars are merged into the saved ones.

The continuous series holds on each day the contract `futures.active_contract` names (the call the
algo will make) and is back-adjusted by difference: at each roll the new contract's close minus the
old one's on the last day both traded is added to every earlier price (`adj_*` columns; `open` ..
`close` stay the held contract's own prices, for P&L). It starts on the first listed contract's roll
day. `fetch` reports a roll whose contracts share no day (adjusted by 0) and counts business days the
held contract has no bar. Checked 12-27 against IB's own continuous MES (`CONTFUT`), which IB adjusts
by ratio: within each contract held, IB's price / ours was constant to 2.2e-4, so both hold the same
contracts on the same days. IB's history is too short for a judge (MES from 2025-03); a vendor's
files would be imported beside it.

### Longer history from a vendor (`sources/futures_vendor.py`, `daily/futures_sim.py`)

IB keeps about two years of expired contracts. Databento's CME feed (`GLBX.MDP3`) starts 2010-06 and
is bought per download (`DATABENTO_API_KEY` in `.env`):

```bash
python -m backtest.sources.futures_vendor download ES,RTY,ZN,GC,SI,CL,6E,6A   # about USD 22 for all of it, 4 GB
```

Everything still to buy is priced first and nothing is bought when the total is over `--max-usd` (25);
a file already there is kept, and `request.json` names the markets the folder holds: asking for another
one there is refused. Daily bars (UTC days), the exchange's statistics (only settlements are read, into
`settle.parquet`) and each symbol's last trade date, sampled monthly: the full definition history
costs as much as everything else. `futures_vendor.series(markets)` gives `futures_data.stitch`'s
series with a day's close = the settlement, and `futures_sim.simulate` runs a forecast over several
markets in whole contracts, volatility-sized, with per-contract costs and rolls. The files are
licensed to their buyer: they stay in the git-ignored data folder.

`daily/futures_trend.py` is the trend rule on eight micro markets, and `algo/futures_trend_algo.py` its
shadow: it works out the book each evening and places no orders. Its one test (2011-2026, USD 170k)
failed: +0.44% a year after costs, t 0.60 against 2.13.

## Simulated vs real fills

**Fees in the checks.** Every real trade carries `pnl` / `fees` as IB charged them and
`pnl_fixed` / `fees_fixed` with each order re-priced at IBKR Pro Fixed ($0.005 a share, $1 min,
1% cap, plus the SEC fee on a sale). The expectations were written under Fixed, so the
net-per-trade check judges `pnl_fixed`: a move to Tiered (planned; it would lower fees by
$0.5-1.2 a trade with no change in edge) must not pass for an edge change. The paper account
still bills Fixed: every saved day 2026-11-24..12-02 re-prices to the cent at Fixed
(`python -m backtest fees DAY --plan fixed`) and ~50% under what IB charged at Tiered, so today
the two columns agree. Each trade also carries `pnl_tiered` / `fees_tiered`: every order re-priced
at Tiered from its fills' liquidity flags (`costs.order_cost`), what it nets on a Tiered account
whatever paper bills; the scorecard rows carry `net_tiered` / `all_net_tiered`. On the saved
2026-11-24..12-02 fills: 419 trades, $857 charged, $443 ($1.06 a trade) more net at Tiered. The
Tiered model is the published schedule, not yet checked against a Tiered bill (paper never
charged one). The sim - real gaps compare the real trade under the
fees the simulator charged (`sim_plan` in the tally: Fixed -> `pnl_fixed`, Tiered -> as charged;
the simulator prices Tiered as all-taker, so real resting fills look better than the sim).
Tally rows written before these columns are Fixed days and sum as their `real_pnl`.

`python -m backtest reconcile ALGO` (`performance/reconcile.py`) re-runs the algo on
today's bars and lines its simulated round trips up with the real ones. The
real ones come from `/orders/executions` filtered by `orderRef algo:<key>`:
partial fills are merged per order and paired first in, first out, longs and
shorts. Trades are matched by symbol, side and entry within
`--match-seconds` (300). The report shows both sides per trade, the P&L gap
on matched trades, and trades only one side made. IB keeps only today's
fills, so run it after the algo's day, with the overrides it ran with:

```bash
python -m backtest reconcile orb --data backtest/data/orb1123 --fetch
```

The algo's pinned dashboard configuration (`run_env` in
`algo_service.ALGOS`; ORB: the forward test's nine `ORB_SYMBOLS`) is added as
`env.` overrides unless `--set` names them, so a run started from the
dashboard is simulated with what it really ran (an algo started by hand
with something else needs that `--set`). `--fetch` first saves today's bars
for the traded symbols and that pinned universe (what it could have
traded), plus any listed (`--fetch A,B`). Use a separate
`--data` folder for a partial day. `--executions FILE` reads saved fills
instead.

A book-driven algo's entries depend on the book it reads, and the simulator's
book is synthetic (built from the bars), so its entries land at other moments
than the real ones. `--books-dir DIR` (also on `run` / `sweep`) serves the
recorded books instead wherever one is at most 2 s old at the simulated
second (`book.RecordedBooks`: the latest row at or before it, never a later
one), e.g. `backtest/data/book_ttr`, every book top trade rate read
(`TTR_RECORD_BOOKS`). Elsewhere the synthetic book is served as before, and
quotes and fills stay the simulator's own either way. `reconcile` prints how many
depth reads were served as recorded: only books the real algo read at that
moment exist, so where the simulation watches another name the book is
synthetic. `reconcile` also takes `--scans-dir` like `run`.

Every run also records the day's totals (trades and P&L on each side,
matched, one-side-only, the matched P&L gap, positions still open, the
overrides) in a running tally, `backtest/results/reconcile_tally.csv`, one
row per algo and day (a re-run replaces that day's row), and prints the
algo's totals over all its days. A paper forward test is judged on those
totals. Each trade is also kept, real and simulated side by side (entry and
exit time and price, P&L; a side that didn't trade is blank), in
`reconcile_trades.csv` beside the tally, and the run prints the mean entry
gap over every matched trade so far, real minus simulated in % (positive =
the real fill was worse), with its t, judged over weeks rather than one day.
That gap mixes two things, so it is also split using the simulator's own
quote at the real entry's second (`sim_quote_at_real_entry`: the ask for a
long, the bid for a short): *timing* = that quote vs the sim's fill (the sim
entered at another moment, e.g. a borderline breakout decided on a forming
bar: strategy noise, not a fill error) and *fill* = the real fill vs that
quote (the fill model's share; ORB's limit crosses the touch by up to 0.1%).
On 2026-11-23 BA's real entry was 0.32% worse, 0.30% of it timing (the sim
had entered 25 s earlier, lower). Only the fill part is evidence about the
fill model. `--tally FILE` records elsewhere; `--tally ''` doesn't record (a
partial-day check, say).

An algo with an entry in `reconcile.EXPECTATIONS` (ORB: -$1.8 net per trade,
sd $12.2, 0.5-4 trades a day, worst single loss $25, from its rule on nine
symbols) also gets the forward test's pre-registered checks under the
totals, each `OK`, `OUTSIDE` or `WAIT` (too few trades or days to judge):
the real mean per trade against -1.8 +/- 2 sd / sqrt(N), judged from 40
trades; real trades per day, judged from 5 days; the summed sim - real P&L
against its noise, 2 sd x sqrt(sim + real trades) / sqrt(2) (outside it, the
line splits the gap into what the different number of trades explains and what
the different net per trade does, and says which to look at first: a side that
trades more loses more in total however good the fills are); and today's worst real trade against the loss limit
(outside it, check that trade's stop and size). Write an algo's expectation
down from its backtests before its paper days are read, not after.
When an algo's configuration changes (another symbol, a new rule), write a new
expectation with `since` = its first day: trades entered and days before it
leave the checks (the scorecard's and the tally's), which say `WAIT` until
trades arrive, while the totals keep everything. order_flow_imbalance moved
from XLF to SOXX on 11-26 without one, and its check pooled both symbols
against XLF's one-day sd: OUTSIDE at -2.57 over 186 trades, where the real sd
($2.98, not $2.00) would have kept it inside. Its expectation was re-set from
the SOXX paper days, and again on 12-27 for its new rule.
Each expectation also carries `run_env`, a fingerprint (`env_fingerprint`) of
the algo's pinned `run_env` in `algo_service.ALGOS` it was written for, and a
test fails while the two differ: a change there has to re-set the expectation
or update the fingerprint with a comment saying why the old one still holds.
Top trade rate's and gap's exclusion lists are built from every algo's paper
symbols, so another algo's new symbol flags them too.

Read it per algo. For ORB on 2026-11-19 the one trade matched to $0.20. On
11-20 only 2 of 5 matched, though the opening ranges were identical: ORB
checks volume on the minute that is still forming, so a breakout near the
1.2x threshold enters or not depending on when in the minute it looks. There,
compare totals over many days, not trade by trade.

### Paper scorecard, every algo

```bash
python -m backtest scorecard                     # after the close; any time is fine
python -m backtest scorecard --date 2026-11-24   # a saved day again
python -m backtest scorecard --window 10         # each algo over the last 10 saved days
```

Saves today's fills to `backtest/data/executions/<day>.json` (IB forgets them
overnight, so run it daily), then shows each algo's real trades after
commissions, what it still holds, its totals over the saved days, and anything
outside the expectation written down for it (`reconcile.EXPECTATIONS`). Trips
are built over all saved days, so multi-day positions count once, on the day
they close; days are New York dates. The saved file also feeds `reconcile
--executions` later. A fill without an algo's tag (a close by hand) trades
against shares held by hand first, as the ownership ledger has it, and what is
left closes the algo's lot: those trades count in its totals and checks, and
are reported as closed by hand. (`reconcile` still lists such a lot as open.)

TWS shows another figure for the day, and a line under the total says how the two fit
together:

```
  total                      73  -406.16  146.53
  TWS at 17:07: -729.09 CAD = -507.45 USD: closed trades -415.95 (test and manual ones too), the rest, mostly open positions, -91.49
```

TWS's is in the account's currency and has every trade and the move of the open
positions since the last close. The total above it is in USD and has the algos' closed
trades only. "The rest" is mostly the open positions; a position closed today that was
opened earlier counts there too, since the closed trades have its whole result and TWS's
day only today's part. The day's last figures are kept (`executions/account.json`), with what the account was worth
(`value_usd`: the dashboard calendar's percentages on a live account). None
are taken once its last session has ended, when IB's turn to the next trading day's, nor
within a minute of a fill, when they are off by hundreds for some seconds. Fills that came
later are in the total above and not in TWS's figure: the line then says how many.

`--window N` (with `--date`, the last N saved days up to that day) reads the saved
fills only and puts each algo's trades over those days side by side: trades, net as
billed, fees, net at Tiered, net per trade, positive days out of the days it closed
a trade, its worst day and the lots it holds at the end. A trade counts on the day it
closed, as in the daily report, so a lot opened before the window and closed inside it
is in; still-open lots' unrealized P&L is not. Stock trades only (option_regime's combos
are not in the scorecard).

End-to-end tests of an algo's order path on paper trade under that algo's tag.
List their fills in `backtest/data/executions/excluded.json`
(`[{"execId": "...", "reason": "orb adoption e2e"}]`) and the scorecard leaves
them out of every total; each row says how many were left out.

A day saved before its after-hours close (20:00, 17:00 on an early close) is
incomplete: IB has dropped the fills after the save. A lot still open at the
end of such a day whose algo's next fill opens the same side again was closed
in the lost window (no algo adds to a position), so it is dropped from the
trips and reported; a lot the next fill closes (a multi-day hold) is kept.
Save times are in `executions/saved.json` (file times for older days). Run it
after 20:00 (the 20:07 evening save) so no day is incomplete.

## How it fits together

- `sim/vclock.py` — an asyncio loop whose clock jumps to the next timer, wired
  into `app.core.clock` (which `now_ny()` and the algos' timers read).
- `bars.py` — bar files. `sources/fetch.py` — pulls them from the backend (paging
  back with `GET /market/history?end=`), or generates fake ones.
- `sim/synth.py` — the market model. `sim/broker.py` — orders, fills, positions.
- `sim/server.py` — the backend's REST surface over those two (`SimHTTP` replaces
  `BackendClient.http`).
- `sim/runner.py` — runs an algo for a window; workers are fresh processes.
- `sim/workers.py` — how many workers run at once: `--jobs` is the upper bound; it starts 2,
  learns each finished worker's peak memory and adds workers only while free memory (minus a
  4 GB reserve, `BACKTEST_MEM_RESERVE_GB`) fits one more; nothing new below 25% free.
  The algo's ledger / journal / open-trade files go to a temp folder per run,
  never `backend/algo/logs/`.
- `sim/report.py` — statistics. `book.py` / `performance/edge.py` / `sim/calibrate.py` —
  recorded books, the edge measurement and the simulated-vs-recorded comparison.
  `daily/engine.py` / `daily/strategies.py` — the daily-close portfolio backtester.
  `performance/reconcile.py` — today's simulated trades vs the algo's real fills.
  Tests: `tests/backtester/test_backtest.py`, `tests/tools/test_book_recorder.py`,
  `tests/backtester/test_backtest_daily.py`, `tests/backtester/test_backtest_reconcile.py`.

## Measuring the real edge

`sim.edge` does not have to be guessed. `algo/tools/book_recorder.py` (the **Book
Recorder** card on the dashboard; it places no orders) saves the live Level 2
book of the top-trade-rate names during the regular session:

```bash
python backend/algo/tools/book_recorder.py      # or Start on its dashboard card
cd backend && python -m backtest edge     # what the recordings say
```

- Every 5 minutes (`REC_WATCH_SECONDS`) it takes the next 3 scanner symbols
  (`REC_DEPTH_LINES`; same eligibility as the algo; `REC_SYMBOLS=A,B` records
  a fixed list instead) and reads each book once a second. A symbol leaving
  its turn keeps a plain quote track for 3 minutes (`REC_FOLLOW_SECONDS`), so
  its last reads still have a price to be compared with.
- Every scanner name it sees during the session is added to
  `data/scanner/<date>.json` (first seen first, merged with a `fetch
  --scanner` list; not with `REC_SYMBOLS`): the day's backtest universe.
- Files: `data/book/<date>/<SYMBOL>.csv` (`book.py`): time, touch, the algo's
  imbalance and the five best prices per side. About 10 MB a day.
- IB allows 3 depth requests at once. Stop top trade rate (and order flow
  with `OFI_RULE=book`) while recording, or split the lines (`TTR_DEPTH_LINES=2` with
  `REC_DEPTH_LINES=1`); otherwise both get holes (error 309).

### Spreads outside the regular session

The spread model (`sim/synth.py`: a base, a term for the bar's range and a
liquidity term from the day's average dollar volume) was fitted on RTH
books. `algo/tools/quote_recorder.py` (the **Quote Recorder** dashboard
card) records the real quote every 5 s in every session to
`data/quotes/<date>/<SYMBOL>.csv` (`quotes.py`; with the touch's sizes,
`bid_size` / `ask_size`), plus, once a second, the quote of every symbol
top trade rate holds to `data/quotes_held/` (`QREC_FOLLOW`), and

```bash
python -m backtest spreads --data backtest/data/ext            # all bar days vs all recordings
python -m backtest spreads --data backtest/data/ext --same-days  # like for like, after fetching those days
```

prints the recorded and simulated median (p90) spread in bp per window
(overnight 20-04, pre-market 04-07 and 07-09:30, regular, after hours
16-20) and their ratio, and the recorded spread while no session trades
(`closed`: Friday 20:00 to Sunday 20:00, holidays, the evening after an early
close; by the market calendar, so those quotes stay out of the clock windows,
and an early close's 13:00-16:00 counts as after hours). IB's 24/7 weekend
session quotes there from Friday 2026-12-18 20:00, at many times the weekday
spread (SPY median 13.6 bp, SOXS 135 bp over the closed-market quotes recorded
to 2026-12-19 13:4x, two thirds of them that weekend's; the rest are holidays and
Sunday evenings). Only live, two-sided quotes
count; a window needs 30 quotes. IB has no 1-minute bars overnight, so that window has no simulated
side (the backtester can't simulate the overnight session). First reading
(2026-11-23 00:22-03:30, overnight only, against 40 extended-hours days):
real overnight medians SOXL 5.6, SOXS 11.4, TSLA 9.7, NVDA 6.7, SPY 1.1,
QQQ 1.3 bp, against simulated pre-market medians of 3.3, 3.7, 1.3, 1.3,
0.7, 0.9; the simulator's extended-hours spreads come out *narrower* than
its RTH ones, since bar ranges shrink and the liquidity term is the whole
day's.

`python -m backtest calibrate` (`calibrate.py`) reads the simulator's book at
the very seconds each recorded one was read and puts the two side by side:
imbalance spread, standing lean, persistence after 1 / 5 / 30 s, entry
signals per hour, how often the quote moves. The signals are counted by top
trade rate's own rule (5-read mean >= 0.6 with the last >= 0.45, only after
the mean was seen inside +-0.25 in the same watch; a gap over 3 s starts a new
watch) and pooled over the group (all signals / all hours: most symbol-days
have none, so a median would read 0); the other statistics are medians.
On 2026-11-25..12-01 the real books fire 2-3x more of them than the
simulator's (Book Recorder, other names: 11.2 vs 5.5 an hour). Top trade rate's own
books (`--book backtest/data/book_ttr --min-reads 60`: its watches last about a minute,
so the default floor of 200 reads leaves out 1,097 of their 1,191 symbol-days) agree:
on 580 symbol-days of 2026-11-25..12-04, other names fire 10.0 real vs 5.5 simulated
an hour, and the simulated imbalance persists longer (after 5 s 0.41 vs 0.27 real;
tick-constrained 0.51 vs 0.35). The report names how many symbol-days the floor left
out. Symbols are split into
tick-constrained (a tick of 4 bps of the price or more) and the rest. It
needs 1-minute bars for the recorded days (`fetch --symbols ... --days 5`,
`--data` for another folder); `--set sim.NAME=value` tries a parameter. The
book model's defaults were set this way (one session, 12 symbols, so re-run
it as recordings accumulate):

- low-priced, penny-wide stocks: the book leans one way for minutes and
  changes smoothly (the `*_tick` parameters), and the quote stays put while
  trades print inside it — the model used to move it in a third of all
  seconds, the recordings in 2%;
- the imbalance's spread (`imb_sigma` 0.25, was 0.35): over 3 recorded
  days (2026-11-16..18, 300+ symbol-days) the real book reads |imbalance|
  >= 0.5 in 4-5% of seconds on the other stocks; at 0.35 the model did in
  14-15% and fired the top-trade-rate entry signal ~3x as often (37 vs 12 an
  hour). Fitted on Nov 16-17, confirmed on Nov 18;
- still open: on the other stocks the recorded imbalance keeps a
  correlation of about 0.06-0.11 after 30 s, the model's is near 0, and the
  model still signals more often than the recordings (13 vs 0-12 an hour);
- depth and level spacing are *not* fitted. The depth feed shows part of the
  market (on high-priced names its best prices sit outside the real quote),
  so it tells how the signal looks, not how much liquidity an order meets.

`python -m backtest edge` (`edge.py`) reports:

1. the correlation between the imbalance and the move over the next 5 to
   120 s, in the simulator's units (the move divided by the symbol's
   per-second volatility x sqrt(seconds), clipped at 3), for a single read
   and for the 5-read mean, with a 90% interval from resampling symbol-days;
2. what followed the entry signal: how often the mid went its way, by how
   many basis points, next to the half-spread an entry pays;
3. whether a few carry that average: the median move, a 10%-trimmed mean, and
   the mean without the 3 symbol-days that push it most in its own direction,
   named, with their share of the total (on 11-23..27 one symbol-day, STAK on
   11-25, was ~70% of the 30-s total; without the top 3 the mean went from
   -18.2 to -1.7 bps). Read these before a decision rests on the mean;
4. the same measurement on the simulator's own book at `sim.edge` 0, 0.1,
   0.2 and 0.3 (30 recorded symbol-days, about a minute), and from that the
   `sim.edge` the recordings correspond to. Backtest with that value (and the
   ends of its interval). The interval covers the recordings' noise, not the
   simulator's; fewer simulated symbol-days left the simulator's own
   correlation at edge 0 off by up to ±0.03.

It says so when there is too little data (under 20 symbol-days or 50,000
reads). `--from` / `--to` pick days, `--enter` / `--last-min` the signal
thresholds, `--horizon` the `sim.edge_horizon` to calibrate at, `--json FILE`
saves the numbers.

## News headlines

`python -m backtest fetch --news AAPL,NVDA,...` adds each symbol's IB
headlines to `backtest/data/news/<SYMBOL>.jsonl` (`backtest/sources/news.py`; one
JSON object per line, oldest first: `time` in UTC with its offset,
`providerCode`, `articleId`, `headline`). IB keeps Dow Jones headlines
(DJ-N, DJ-RTA, DJ-RTE) for about six months on a rolling window and
Briefing.com (BRFG, BRFUPDN) sparsely back to late 2023, so what isn't
archived in time is gone: run it at least monthly (a rerun takes well under
a second per symbol when nothing is new). Each run pages back from now with
`/news/headlines?start=` (an exclusive "before" cursor; the next one is the
page's oldest minute + 1, since a page can end mid-minute) until it meets
the archive, then merges by `articleId`. A failed request saves nothing for
that symbol, so a later run can't leave a gap behind a partial one.

The simulator serves the archive as `/news/headlines/{symbol}` (newest
first, with `total_results`, `provider_codes` and the `start` cursor), each
headline `sim.news_delay` seconds (default 60) after its stamp: stamps are
whole minutes and a story reaches the feed after it is stamped, so serving
it at the stamp would be look-ahead. Sweep `sim.news_delay` (e.g. 60, 180,
600) before trusting a fast-reaction result. `--news-dir` picks another
archive. `news_sentiment` runs continuously (like the multi-day algos), since
it holds across sessions and a restart would baseline the night's headlines
as seen. Only headlines: article bodies aren't archived or served. A backtest
needs 1-minute bars (with `--ext`) for the same symbols and months.

First run (2026-11-23, 20 symbols: the news algo's 8 plus ORB's): 33,057
headlines in 12 s, about 31,000 of them June-November 2026, 5.9 MB. ETFs
carry few (SPY 51, QQQ 66, IWM 53): news is per company.

## Recorded scans

IB keeps no scanner history, so the Scan Recorder
(`algo/tools/scan_recorder.py`) saves the scans in `backtest.recordings.scans.JOBS` on
every trading day to `data/scans/<date>/<CODE>.csv` (see `scans.py`). Two
pieces turn a recorded day into a backtestable one:

- `python -m backtest fetch --scans 2026-11-24,2026-11-25` fetches 1-minute
  bars for every name recorded on each of those days, ending that day (one
  5-day request per name and day unless `--days` says otherwise; add `--ext`
  for extended hours and `--daily "1 Y"` for daily bars, fetched once per
  name; `--update` asks only from the last day already held, the same bars
  for less loading, as the nightly routine does). Run it the same evening or any time within the months IB keeps
  1-minute bars. `--scans-dir` reads recordings from elsewhere.
- The simulator answers `/watchlist/scan/{code}` from the recordings
  (`scans.SimScans`; `run` / `sweep --scans-dir`): at sim time it returns
  the day's latest snapshot whose real recording time (`ts`) is at or before
  it, cut to `limit`. Before the day's first snapshot, or for a day or scan
  never recorded, it answers 404 instead of an empty list, so a gap in the
  recordings can't pass for a day with nothing in play. Filters in the
  request are ignored: the snapshot is what the recorder asked for.

An algo that picks its universe from a scan runs unmodified this way; a
backtest is only as wide as the recorded days.

## Getting closer to reality

Beyond the edge, the model's other knobs can be calibrated too: compare a backtest of
a day the live algo traded with that day's `top_trade_rate_journal.csv`
(trade count, fill prices, R multiples) and adjust `sim.*` until they agree.
Real historical depth (e.g. Databento MBP-10) or the recorder's files (they
hold the book itself, not only its imbalance) could later replace the
modelled book behind the same `MarketSim.book()` call.

## top_trade_rate exits on 5-second bars (`exits.py`)

Minute bars hide what an exit needs: a gain that lasts 20 seconds. `python -m
backtest exits fetch --days DAY,...` pulls IB's 5-second `BID_ASK` and `TRADES`
bars for every journal trade's window (entry to exit + 60 min, capped at 15:56
or 12:56 on an early close, merged per symbol-day; 11 s apart for IB's pacing) into `data/ttr_5s/<day>/`.
`python -m backtest exits replay --days ... [--ladder ...]` replays each real
trade from its real entry along those bars (1-minute `ttr_dyn` bars where they
end), with the stop, trail trigger and trail start the algo really placed (read
from its run logs: the stop is priced off the entry limit, not fill +- R) and
trade prints clipped to the bid / ask range. R is the distance the stop was sized
for, limit -> stop (the limit recovered from the logged stop and the journal's
`stop_pct`): a short's trigger sits a tick past the all-cost line since XS1 (12-08),
so the trigger no longer gives R. Shorts from 11-30 close at the touch once 600 s
have passed short of +0.5 R (ST10; under the exit as logged, also only while IB's
stop hasn't converted), for a challenger ladder too; those trades (journal reason
`time`) are in the sample, as are the exit ladder's break-even stops (`breakeven-stop`, from 12-16):
the sample is the stop / break-even stop / trail / eod / time exits, never chosen by how a trade ended among them. A ladder's `cut=C`
(e.g. `--ladder be=0.05,lock=0.5:0.25,trail=1.5,w=0.5,cut=0.7`) adds an early adverse cut: once the price is C R
against the entry while the stop is still beyond that level, the trade closes at the touch (the cut level, or the bar's
open if it gapped past, less the half spread), reported as exit `cut`. That is a resting stop's fill; a live cut is
software (it sees the touch, then sends a marketable order), so `cut_lag=S` fills it at the open of the first bar starting
S seconds after the touching bar (the broker stop still works meanwhile and fills first if reached, or if that bar opens
through it) and `cut_bp=B` adds B bp of slippage. A cut challenger's judge pre-registers both: on R72's tune days
11-24..12-16, `cut=0.8` vs X5 was +0.001 R/trade as a resting stop, +0.002 with `cut_lag=5` and -0.003 with `cut_bp=5`.
The report always labels a cut with both fields (`cut=0.8,cut_lag=0,cut_bp=0`) and warns when the challenger's or
the baseline's cut is costed as a resting stop (both 0), so an uncosted cut result can't pass for a costed one.
What to set, measured on top trade rate's software closes (its short time stops, 11-30..12-18, 174 matched to their
fills): the close is sent a median 0.54 s after the decision (p90 0.99 s; the backend cancels the broker stop first)
and fills within a second (p90 1.0 s), at the far touch (median 0.00 bp past it, n 106 with an arrival quote). The
monitor looks every 5 s, so a touch is seen 0-5 s late: a software cut fills ~0.6-5.6 s after the touch, between
`cut_lag=5` and `cut_lag=10` on 5-second bars. Judge both; `cut_bp=0` (the replay already pays the half spread).
A time stop fires in a quiet book, a cut in an adverse move: the touch can move within that second, so `cut_bp` is a
lower bound there.
It prints:

- **baseline**: what the challenger is judged against: by default the pre-ladder exit (break-even at
  +0.5 R, then a trail); `--baseline x5` (or any ladder) from 2026-12-16, when the algo runs the X5 ladder. On
  12-16 the X5 replay tracks the real exits closer than the pre-ladder one (corr +0.96 vs +0.91, mean |gap|
  0.077 vs 0.113 R, 43 trades).
- **validity**: the shipped exit as logged vs the journal's real R (from 2026-12-16, `LADDER_FROM`, the order as
  logged is the X5 ladder's: at the trigger the stop moves to the logged level, IB's, priced off the entry limit, then
  X5's lock and trail; 12-16, 54 trades: corr +0.947, mean |gap| 0.062 R, vs +0.911 / 0.080 R under the old model) (11-24 / 11-25:
  corr +0.99, mean gap -0.024 R, mean |gap| 0.051 R over 54 trades; 12-08..12-11:
  longs corr +0.992, mean |gap| 0.040 R over 52, shorts +0.921, 0.044 R over 53, one
  of them -1.00 R: a trail starting a tick past its trigger, whose order inside a
  5-s bar the replay can't see). Trust a ladder's numbers only on days where this holds.
- per exit: mean / median R, **failure** (never above entry + all costs: the
  entry's doing), **give-back** (above the cost line, then a loss), **capture**
  (net / peak gain of the trades that got above the cost line).
- the challenger minus the shipped ladder per trade, without its largest
  difference, paired t, and per day.

`--ladder` fields: `be` (R past the cost line that moves the stop to the cost
line; `be_entry` counts from entry, as the shipped exit), `lock=AT:LOCK` (lock
entry + LOCK R once the best is AT R past entry; repeatable), `trail` (R where
the trail starts), `w` (its width in R below the third tier; the algo's tiers
above). Limits: fills are modelled (stop or gapped open, less the half spread),
manual / outage exits are not modelled (`stop`, `trail`, `eod`, `time` only).


## IB connection outages (`ib_events.py`)

The backend appends each change of its IB connection to `backtest/data/ib_events/<day>.jsonl`
(`app/core/ib/conn_events.py`, a recording): its own start and clean stop, the API session to TWS
connected / lost, failed connection attempts (one line per new error message, not per retry),
TWS's link to IB's servers lost / restored, the live feed lost to a competing login / restored, and
TWS connected but not answering its API (two missed heartbeats; dated from the first) / answering again.
`python -m backtest outages [DAY ...] [--dir DIR]` turns a day into spans: `down` (no session,
TWS cut off from IB, or TWS hung), `off` (the backend stopped), `unknown` (nothing recorded) and `data lost`,
and the regular-session minutes each covers. A day starts in the state the previous recorded day
ended in. Read it before a judge or a scorecard reads a day the algos may have sat out: the
algos can't enter while it is `down` or `off` and pause entries while `data lost`; `unknown` says
nothing either way. Recorded from 2026-12-02; earlier days are `unknown`.

## Checking recorded tick days (`tickcheck.py`)

`python -m backtest tickcheck [DAY ...] [--dir DIR] [--symbols SPY,QQQ]` reads each symbol's
quotes and trades of a day (CSV, gzip or Parquet) and grades OK / WARN / FAIL what would silently
bend a tick judge: rows stamped before the row ahead of them (the judges binary-search on time),
repeated rows, crossed / locked quotes (the judges drop them), non-positive values, prices off the
cent grid, the first / last regular-session quote vs the open / close (60 s), the longest silence
(WARN > 60 s, FAIL > 300 s) and reported prints more than 5 ticks outside the quote of the second
around them. It also prints the spread in ticks, the unreported and the sub-penny share of prints
(context only: midpoint and retail executions are legitimately fractional). Exit status 1 on any
FAIL. Thresholds are for names that quote many times a second (SPY / QQQ).

Non-positive values and far prints are judged on the regular session only, the judges' window.
Outside it they are context: `ext_bad_quotes` (the stream's first row at 04:00 is one-sided, an
ask of 0) and `ext_far_prints`, the share of extended-hours prints away from the quote (on the
first real day, 2026-11-30 pre-market, about half of SPY's and QQQ's, nearly all FINRA TRF
reports with the Form T condition: off-exchange, legitimately away from the lit quote). A
one-sided row inside the session still FAILs: a bid of 0 passes the judges' `ask > bid` filter.

`ext_max_silence_s` (and `ext_max_silence_at`, New York time) is the longest stretch of the
extended sessions with neither a quote nor a print: what the Tick Recorder's staleness alert sees
(its newest file's age; `records.stale_seconds`, 300 s). Context only. On 2026-11-30 it was
34 s (SPY) and 23 s (QQQ), both in 17:00-18:00: quotes paused for up to 110 s while the index
futures took their daily break, but prints kept coming and still fell inside the last quote, so
the quote held still rather than went missing. `after_close.sh` runs tickcheck at about 16:37,
before the after-hours session ends; `scripts/tick_close.sh` runs it again on the whole day just
closed (`after_close/<day>/tickcheck_full.txt`).

## Per-second features from tick days (`tickfeatures.py`)

`python -m backtest tickfeatures [DAY] --out DIR [--dir DIR] [--symbols SPY,QQQ]` writes one row per second of
the regular session to `DIR/<DAY>_<SYMBOL>.csv`: the quote at the end of the second (mid, spread, top-of-book
sizes, their imbalance, the size-weighted microprice vs the mid, quote age and updates), the second's
buy / sell volume (reported prints, Lee-Ready as `app/core/market/trade_flow.py`), unreported volume (mostly odd lots)
and prints, 5 / 30 s flow imbalance and mid returns, and the labels `fwd_1` / `fwd_5` / `fwd_30` / `fwd_60`
(the mid's move h seconds ahead, bp). Every feature uses rows stamped at or before the end of its second; only
the `fwd_*` columns look ahead. It also prints each feature's correlation with `fwd_5` and `fwd_30`, as a
description: a study judges its features on days it didn't look at. It streams the day
(`ticks.iter_rows`, Parquet in 65,536-row batches) and classifies each print as quotes and prints are merged in
time order, so memory stays flat: a SPY + QQQ day (2026-12-02, 9.3M QQQ quotes) takes about 10 s and 0.28 GB
(it was 16 s and 5.5 GB reading whole days; the output is byte-identical on the 3 recorded regular sessions 2026-11-30..12-02). `ticks.read`
still returns a whole day as a list; `tickcheck` streams too (2026-11-30 QQQ: 6.15 GB -> 0.55 GB peak, results
identical on every recorded day), reading a day whole only for the prints check of a day already FAILed for
rows out of time order.

## Charged commissions vs the fee model (`fees.py`)

`python -m backtest fees [DAY] [--plan fixed|tiered] [--dir DIR]` compares each stock order of a
saved day (`data/executions/DAY.json`, default the latest) with `app.core.orders.costs.order_cost` under
the plan (default `IB_PRICING`). It prints:

- the totals, the median error and the orders within 1 cent;
- the same, by the order's liquidity (every fill added / removed / routed, mixed, unknown), by
  price (under $2.50, where venues charge more and the model doesn't), by session (RTH / EXT /
  OVERNIGHT at the order's first fill, from `app/core/market_calendar.py`: venues and fees differ
  outside regular hours, and the planned 23x5 hours may bring new ones), and by owner (`orderRef`);
- the 5 worst orders.

On tiered, it also prints the venue fee per share IB applied to single-class orders, backed out as
charged minus commission, clearing and SEC fee (the model assumes +$0.003 taking, -$0.0015
adding); orders where the 1% cap or the zero floor binds are left out of that estimate. Fills in
`excluded.json` (e2e tests, fee probes) are listed on their own, after the day's orders.

On the Fixed days 11-24 and 11-27 every order is within 1 cent. It is the check to run before
setting `IB_PRICING=tiered`, and whenever a day's fees look off.

## Execution quality vs the arrival quote (`execq.py`)

`python -m backtest execq [DAY ...] [--dir DIR] [--bars DIR,...]` measures each stock order of the saved day(s)
(default the latest) against the quote it was sent into: the `arrivalBid` / `arrivalAsk` the
backend saved on its fills (`app/core/orders/arrivals.py`). Per order, from the average fill price:

- `bp`: signed distance from the arrival mid in basis points (positive = paid: bought above or
  sold below the mid);
- half-spreads (`hs`): 1 = filled at the far touch (a plain marketable order), 0 = at the mid,
  below 0 = a passive fill, above 1 = beyond the touch (the book moved or the order swept);
- `$`: shares x the signed distance.

It prints the coverage (orders measured; without an arrival: stops, bracket children, an order
not preceded by a streaming quote, another client's; arrivals older than 5 s are counted, not
measured), then the medians and the dollar total by owner, liquidity, session and arrival source
(`quote` = the NBBO line, `depth` = the top of an open Level 2 book, partial venues), the 5 costliest
orders, and the `excluded.json` fills apart. Days saved before the arrival quote existed (up to
11-30) have no arrivals, so the report says "none measured".

Coverage is also split by owner and leg, `open` or `close`, so a leg that is never measured shows up.
An order is a close when IB booked realized P&L on one of its fills (`realizedPNL`: 0 or null on
opening fills). This is account-level, so a sell that reduces another owner's long counts as a
close. On 11-30..12-03 the closes of gap continuation (1 of 20 measured), ORB (1 of 17) and top
trade rate (1 of 126) were almost all unmeasured, against every one of their opens. Stops and
trails have no arrival by design. A market or limit close goes unmeasured when nothing streamed
its quote when it was sent.

Short sales are also grouped by SEC Rule 201 (the short sale restriction, SSR): restricted, not
restricted, or unknown. Under SSR a short sale can't take the bid, so it rests a tick above it
and fills passively or later. A sell counts as a short sale when the account's position in the
symbol before it is zero or short, summed over every saved day's fills (IB nets shares by
symbol; a long older than the saved fills reads as a short). The state comes from saved bars
(`--bars`, default `scans_bars,ttr_dyn`, which `after_close.sh` fetches before it runs `execq`):
restricted when the previous trading day's regular-session low was <= 0.9 x the close before it
(a trigger lasts the rest of its day and the next), or when a regular-session minute finished
before the order had a low <= 0.9 x the previous close (the trigger is set in regular hours only,
[SEC Rule 201 FAQ](https://www.sec.gov/divisions/marketreg/rule201faq.htm) 1.2). Missing bars
give unknown, and IB's bar lows can differ by cents from the listing market's trigger price.

Stop fills get their own section: each order whose fills carry `stopOrderType` / `stopPrice`
(saved from 2026-12-07; the level TWS last reported before the fill, a trail's ratcheted
`trailStopPrice`) is measured against that level, `side x (fill - stop) / stop` in bp (positive =
filled past the stop) and in dollars, by owner and by stop type, with the costliest three. A trail's
(TRAIL / TRAIL LIMIT / FIX PEGGED) reported level can lag its last ratchet, which reads as a fill
better than the stop. Beside it, the fill against the mid of the quote already streaming when the
stop filled (`stopBid` / `stopAsk`), in half-spreads; a quote older than 5 s, or whose mid is more
than 0.5% from the fill (a line that stopped updating can carry a young age), is counted, not used.
On 12-08..12-10 (55 stop orders): median +2.2 bp, mean +3.6 bp past the stop (the break-even stop's
model assumes 2 bp slippage, `app/core/orders/costs.py`).

## Markouts after the fill (`markout.py`)

`python -m backtest markout [--days DAY,...] [--data DIR]` puts each saved stock order (fills merged,
the first fill's time) against the mid 5, 15, 30, 60, 300 and 900 seconds after it filled, signed by
its side, in bp, per owner x leg (open / close: IB booked realized P&L on a fill), with the closes a stop
filled (`stopOrderType` on a fill, saved from 2026-12-07) in their own `close stop` group: a stop fires into a
move, a chosen exit doesn't, so the two are never pooled:

- **markout** = side x (mid(t+h) - fill) / fill: what the fill was worth h later, the spread paid
  included. Positive = the price went the order's way.
- **drift** = side x (mid(t+h) - mid0) / mid0: the move after the fill without its spread.
  Steadily negative on entries = adverse selection (the order traded with better-informed flow);
  negative on exits = the price came back after the close. `mid0` is a quote known at the fill, never
  the fill's own 5-s bar (a stop fires inside a fast move, and that bar's average still holds the
  quotes from before it): the arrival quote (market / limit orders), else the quote when a stop filled
  (`stopBid` / `stopAsk`, recorded from 2026-12-07), else the bar before the fill's. For a stop exit
  the bar before is the quote before the move that fired it, so its "paid" includes that move.
- **paid** = side x (fill - mid0) / mid0, per `mid0` source: what the fill cost against it.

Cells read mean (t of the mean) [orders measured]; an order without a bar at a horizon isn't
counted there (never as 0), and owners with no quotes at all are listed at the end. The mid is the
average bid / ask of IB's 5-second BID_ASK bar holding the moment, from `data/markout_5s/` (written by
`python -m backtest markout fetch --days ...`: each order's fill - 30 s .. + 15 min, all sessions,
1-hour requests 11 s apart for IB's pacing, only for orders not covered yet; `--dry` counts them),
else `data/ttr_5s/` (`exits fetch`). The e2e / probe fills in `executions/excluded.json` are left out.
Limits: the 5-s bar is an average over its 5 seconds, so the 5 s horizon is coarse; IB stamps
fills to the second; an order with several fills uses its first fill's time and average price.

## Company data and the memory report

```bash
python -m backtest fundamentals        # company figures by filing day, from the SEC's nightly file (SEC_USER_AGENT)
python -m backtest short-interest      # FINRA's counts not loaded yet (all since 2017)
python -m backtest earnings            # the earnings calendar from IB's scanner, through the backend; IB refuses it at times
python -m backtest memory 2026-12-02   # what held this machine's memory at its tightest (Memory Recorder's samples)
```

The simulator serves all three as they were known before the simulated day.

## What to back up: the data catalogue

`backtest/datasets.py` puts everything the platform writes in one of four tiers, so
"what do I back up, what can I re-fetch, what can I delete" has one answer that is
tested rather than remembered:

| Tier | Meaning | Examples | Policy |
|---|---|---|---|
| `recording` | irreplaceable: IB keeps no history, or the run can't be repeated | `ticks`, `book`, `book_pre`, `book_ttr`, `book_ofi`, `quotes`, `scans`, `scanner`, `executions`, `news`, the top_trade_rate journal / rank / turns files | back up daily |
| `market` | bars and daily closes fetched from IB for research | `scans_bars`, `ttr_dyn`, `bars30`, `orb20y`, `ext`, daily sets | no backup: re-fetch (hours of IB pacing for the big ones) |
| `derived` | results computed from the others | `backtest/results/*` | archive now and then; the research log holds the conclusions |
| `state` | pids, env snapshots, console and run logs, ownership ledgers | `algo/logs/*` | never |

```bash
python -m backtest data                 # what exists, by tier, with sizes; exit 1 if a folder has no entry
python -m backtest data --plan          # everything a backup uploads, as local path -> S3 key prefix
python -m backtest data --plan --no-sensitive   # without fills / trade books (account data)
```

A new recorder or data folder needs a `CATALOG` entry (a test ties every recorder in
`algo_service.ALGOS` to a `recording` entry, so a recorder can't ship without a backup
decision). Recordings with account numbers or fills are marked `sensitive` and left out of the
plan unless asked for. Off-machine copies (for example S3) use the `recordings/{data,journals,
results}/<name>` keys the plan prints, one prefix per source, the date folders kept as they are.

### Off-machine copy (S3)

One private bucket (public access blocked, encrypted, versioned) in `ca-central-1`, laid out by
tier at the top level, the local folder names kept underneath. What is stored as plain files and
what as an archive follows how each is used:

```
recordings/{data,journals,results}/<name>/...   one object per file   ticks (.csv.gz per day), books, quotes, scans, news, rank csv
sensitive/{data,journals,results}/<name>/...    one object per file   fills, trade journal, option / pairs books, reconcile tallies
sensitive/memory/...                            one object per file   Claude's memory folder (research log, register, backlog)
market/<name>.tar.gz                            one archive per set   bars and daily closes from IB
derived/<name>.tar.gz                           one archive per folder  backtest and research outputs
```

| Use | Where | How |
|---|---|---|
| Look at or analyse one day of ticks / books / quotes | `recordings/` | `aws s3 cp s3://<bucket>/recordings/data/ticks/2026-11-30/ . --recursive`: per-file objects, so a day or a symbol is a single copy |
| Lose the disk: get everything back | all four | `aws s3 sync s3://<bucket>/recordings/ backend/backtest/` per prefix, then the archives below |
| Restore a bar set or a results folder | `market/`, `derived/` | `aws s3 cp s3://<bucket>/market/scans_bars.tar.gz - \| tar xz -C backend` (paths inside are relative to `backend/`, so it lands where it was) |
| Restore the research log and register | `sensitive/memory/` | `aws s3 sync s3://<bucket>/sensitive/memory/ ~/.claude/projects/<repo path with - for />/memory/` |

Reads need the admin profile: the upload user can only put and list. `recordings/` and
`sensitive/` stay per file because they grow daily and are read a day at a time. `market/` and
`derived/` are static sets of thousands of small text files, 5-8x smaller gzipped (1,981 MB of
market data is 328 MB in 40 s here), and Glacier Instant Retrieval bills an object under 128 KB as
128 KB, so one archive each is cheaper and uploads in minutes.

Never copied: `state` (ledgers, pid markers, env snapshots, run logs: restoring old state would
confuse a live session), `.env`, keys, code (git has it). Objects move from Standard to Glacier
Instant Retrieval after 30 days and old versions expire after 30 days (one lifecycle rule for the
whole bucket). The upload-only IAM user has put on the four prefixes and list on them, no read and
no delete.

Rules:

- **Finished days only.** Today's folders are still being written; a copy of a growing file is
  re-uploaded every run, and a tick day's `.csv` would sit next to its later `.parquet` (the copy
  can't delete). Anything with today's date in its path is skipped, after `ticks.compress` has run.
- **Archives only when changed.** An archive is rebuilt and uploaded when its signature (file count,
  bytes, newest mtime) differs from the last upload, kept in `backtest/data/.s3_archives.json`
  (lose it and everything is re-uploaded once, which is harmless).
- **Never delete from the bucket side.** The profile has no delete; pruning is a separate,
  verified, manual step with the admin profile.
- **Settings in `.env`, keys in `~/.aws/credentials`** (`TICK_S3_BUCKET`, `AWS_PROFILE`, `AWS_REGION`).

`python -m backtest data --sync [--dry-run] [--no-sensitive]` (`backtest/offsite.py`) does this: one
`aws s3 sync` per recording folder (a single file such as the rank CSV is copied), skipping dotfiles,
never `--delete`, always `--profile $AWS_PROFILE`. Without the three settings it prints "skipped"
and succeeds. `scripts/after_close.sh` runs it last (step 9, after `DONE.txt`, so a slow first
upload never holds the day's data steps) and writes `after_close/<day>/s3_sync.txt`; a growing
single file (a journal) is re-uploaded each run, and versioning keeps the old copy for 30 days.
A new catalogue entry is backed up by its tier with no further work.
