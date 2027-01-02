# Trading Algos — Operations Runbook

Standalone strategies that trade through the FastAPI backend. Each one runs as
its own process, but **none of them opens an IBKR connection** — they drive the
backend REST API over HTTP (default `http://localhost:8000`, override with
`BACKEND_URL`), so the backend keeps the single IB session and the algos never
compete with it (or each other) for market data.

```
top_trade_rate ────────┐
soxl_soxs ─────────────┤
orb ───────────────────┤     ┌──────────────┐        ┌─────────────┐
vwap_reversion ────────┼─────│ FastAPI      │── IB ──│ TWS/Gateway │
gap_continuation ──────┤     │              │        │             │
news_sentiment ────────┤HTTP │ backend      │  API   └─────────────┘
etf_dual_momentum ─────┤     │ (1 session)  │
rsi_pullback ──────────┤     └──────────────┘
month_end_treasury ────┤
low_close_rebound ─────┤
pairs_stat_arb ────────┤
order_flow_imbalance ──┤
option_regime ─────────┤
agent_desk ────────────┤
agent_releases ────────┘
```

Backend positions (`GET /positions/`) are every algo's source of truth for
what is held; on restart each algo adopts its existing positions and re-arms
protective stops rather than double-buying.

## Shared conventions

All algos follow the same execution rules (mechanics in `utils/`):

- **Marketable limits priced off the live bid/ask** (`/market/quote`): buys
  cross the ask, sells cross the bid, plus a small buffer. Never off a stale
  "last".
- **Spread gate**: no new entry when `spread/mid` exceeds the algo's
  `MAX_SPREAD_PCT` — the round-trip cost would eat the edge. Exits never gate.
- **Orders never rest**: an unfilled or partially filled limit is cancelled
  immediately, so it can't fill later as an orphan and grow the position.
- **Entries carry their stop**: the RTH entry algos (ORB, VWAP breakout, gap
  continuation, top trade rate, order-flow imbalance) enter via `BackendClient.buy_with_stop`, an
  IB bracket whose protective stop is live at the broker the instant the entry
  fills. The stop is priced before the fill, off the limit (the worst-case
  fill). A partial fill swaps the full-size attached stop for one sized to the
  filled shares; an attached stop IB rejected is replaced by a standalone one.
- **Cancel-then-place for protective stops**: never two live SELL stops on one
  position (two could both fill and flip the book short).
- **Valid ticks**: the backend snaps every price to a legal increment ($0.01 at
  or above $1, $0.0001 below), so algos may send raw computed prices.
- **Daily loss limits** halt new entries for the day; exits always run. Above the algos' own ones stands the
  account's (`IB_DAY_LOSS_PCT`, 3% of its value, `app/core/orders/day_loss.py`): on a live account the backend then refuses
  whatever would open or add to a position, from anyone, with a 403; on paper it only warns.
- **Live data only**: no algo opens a position, and no software stop acts,
  while the backend reports market data isn't live (another session on the
  same IBKR username — typically the mobile app — holds the live feed, so
  prices are delayed/frozen). Broker-held stops keep working; software stops
  hold their last trusted level until live data returns.
- **Per-run logs** are written to `backend/algo/logs/<name>_<timestamp>.log`.

## The allocator: how much each algo trades

The algos decide what to trade; the backend decides how much (`app/core/allocator.py`, set on the dashboard's *Allocator* card, kept
in `backtest/data/allocator/`: `settings.json`, and in `changes.jsonl` every change with its time, who and why). Every trading algo
multiplies its usual size (dollars, or dollars at risk) by its answer, asked at the first purchase of a day. No exit or stop depends on
it (a pair's dollar stop goes with what the pair cost), a hard cap in dollars never rises with it, and if it doesn't answer that day's size is the usual one. Two parts, each with its own switch, **both off** as shipped: every algo then
trades its usual size, and the card shows what each part would give.

- **By the market's state** (VIX): see `low_close_rebound_algo.py` below.
- **By risk**: on the first session of a month each algo gets one over the standard deviation of its last 126 sessions'
  results, 0.5 to 1.5 times the mean, scaled so that the average stays 1. It needs 126 saved sessions of an algo; from 20 on
  the card shows what it would be. A trade opened at another size is converted to the usual one first
  (`backtest/data/allocator/<day>.json` records the sizes given).
- **Shadow record**: beside the sizes given, each day's file keeps under `would` what each algo would have been given
  with both parts switched on, from its first purchase that day. While the switches are off this is the allocator's paper
  record: the day's real fills at size 1 next to the size it would have used. Only the sizes given convert a day's result.

Every algo has a line in `DECIDED` that says for each part whether it follows it, or why not; the card shows the reason beside the
algo's two boxes, where the owner can decide otherwise. By state only the two rebound algos follow. An algo that trades both ways, or
buys as well as sells options, isn't one bet on the market's state: it joins once a test has shown that for each of its sides. By risk
all follow but dual momentum, month-end and options. `tests/server/test_allocator.py` fails for a new algo without its line.

| Six algos' replayed trades, 2010-04..2026-12, after costs (Tiered) | Result | Mean / sd a year | Largest drawdown |
|---|---|---|---|
| Fixed sizes | $30,189 | 0.60 | $6,964 |
| By risk | $31,960 | 0.75 | $5,096 |
| More for those that did well lately | $29,516 | 0.56 | $8,425 |

So the allocator never gives more for recent profit. By risk was better in both halves, in the first only just (0.73 to 0.75),
and all of these days had been read before for other questions.

It was tested with six algos (low close, RSI, VWAP, ORB, gap, pairs), not with the others: test it again with all before switching it on.

The product of the two is kept within the algo's own bounds (0.5 to 1.5) and under one ceiling (1.5). A new algo needs one line,
`NOTIONAL * await self.backend.size_today()`; and its line in `DECIDED`; the same test finds one that forgets either.

## Running

The backend must be up first (`./start.sh start` or `fastapi dev backend/main.py`).

```bash
python backend/algo/top_trade_rate_algo.py
python backend/algo/soxl_after_fall_algo.py
python backend/algo/opening_range_breakout_algo.py
python backend/algo/vwap_breakout_algo.py
python backend/algo/gap_continuation_algo.py
python backend/algo/news_algo.py   # NEWS_RULE=quick (the script's default) | drift (paper) | trail
python backend/algo/etf_dual_momentum_algo.py
python backend/algo/rsi_pullback_algo.py
python backend/algo/month_end_treasury_algo.py
python backend/algo/low_close_rebound_algo.py
python backend/algo/pairs_stat_arb_algo.py
python backend/algo/turn_day_algo.py
python backend/algo/option_regime_algo.py
python backend/algo/agent_desk_algo.py          # paper only; needs requirements-agents.txt and access to Claude
python backend/algo/release_reader_algo.py      # the same; results releases
python backend/algo/tools/book_recorder.py      # records Level 2 books; never trades
python backend/algo/tools/quote_recorder.py     # records bid/ask in every session; never trades
python backend/algo/tools/memory_recorder.py    # records which processes hold the machine's memory; never trades, no IB
python backend/algo/tools/scan_recorder.py      # records IB scanner results; never trades
python backend/algo/tools/discord_notifier.py   # fills, hourly highlights, alerts to Discord; never trades
```

Or from the dashboard: each algo card has **Start**, and while running
**Stop** and **Stop & flatten** (each behind a confirmation). These call the
backend's `POST /algos/{key}/start` and `POST /algos/{key}/stop[?flatten=true]`;
a started algo is a detached process (its own session, so backend reloads
don't kill it) whose console output goes to `logs/<key>.console.log`.

### Stopping

Every algo's `main()` is `utils.runtime.run_algo`, which understands three
signals (also usable by hand with `kill`; the pid is in `logs/<key>.pid`):

| Signal | Effect |
|---|---|
| `SIGINT` (Ctrl+C) / `SIGTERM` | Stop. Positions **stay open with their broker stops**; the next run adopts them. An order step in progress (an entry waiting for its fill, a stop being replaced) is finished first, at most 25 s; a second signal stops at once. |
| `SIGUSR1` | **Stop & flatten**: the run loop is cancelled, the algo closes only the positions *it* holds (`flatten_owned()`, never close-all), cancels their exit orders, and closes again every 10 s while a positions read still shows them held, for up to 2 minutes; then exits. The log ends `flatten finished; stopping` once flat, else `flatten error: still holding ...`. The intraday algos and SOXL/SOXS and news then put a protective stop back on what is still held (their own stop level; a stop still working counts for the shares it has left, so a part-filled one gets a stop for the rest only) and log which symbols got one; the other algos (dual momentum, RSI, low-close rebound, pairs, options: no stop by design) log that none was put back (check the account). |

Outside regular hours a flatten's closes are marketable limits that may queue
until the next session.

## The algos

### `top_trade_rate_algo.py` — the pullback rule (on paper from 2026-12-31)

The dashboard starts it with `TTR_RULE=pullback` (`utils/pullback.py`). **It was not backtested.**

- **May trade:** the scanner's common shares and ADRs at $5 or more, $20M a day, spread 0.20% or less,
  with a company score in the better half (`utils/company_score.py`). The score reads the SEC file that
  `python -m backtest fundamentals` builds: without it, nothing is bought.
- **Buys** (regular session, on finished 5-minute bars): price above the open and VWAP, volume twice normal,
  a pullback to within a quarter of a daily range of VWAP in the last 30 minutes, a close above the three
  bars before it, no further than half a range above VWAP.
- **Leaves:** stop one daily range under the entry; from one range up IB makes it a trail one range behind;
  15:55 at the latest.
- **Limits:** $1,500 a trade, one a stock a day, four a day, three at once, no buying after -$300.
- **Back to the order book:** set `TTR_RULE` to `book` in its `run_env` and restart it.

### `top_trade_rate_algo.py` with `TTR_RULE=book` — order-book imbalance (sessions switchable)

Entries depend only on the order book. IBKR's TOP_TRADE_RATE scanner names the
active stocks every minute, and IB allows only 3 concurrent Level 2 requests,
so 3 of them are watched at a time (`TTR_DEPTH_LINES`; with the flip exit on,
held positions it guards take some of them). Other depth users, such as the
order-flow algo, share those 3 lines.

**Which names get depth** (`TTR_RANK=1` by default; `rank_score` in the algo): every
scan, each eligible scanner name is scored from data that isn't limited the
way depth is — its quote (sampled every 10 s) and its 1-minute bars (read once
per scan and reused for the stop width):

| Part | Weight | |
|---|---|---|
| cost | 0.20 | tight spread (0 at 20 bps or wider) |
| move | 0.15 | median 1-min range against the spread (1 at 20×) |
| trend | 0.20 | a fast move **either way**: the larger of the last 5 bars' move and the mid's 60-s move, each in units of the stock's 1-min volatility |
| surge | 0.20 | volume of the last 3 finished bars against the 30 before (1 at 4×) |
| activity | 0.10 | dollar volume of the last 5 bars, ranked among the candidates |
| scanner | 0.15 | IB's trade-rate rank |

A part that can't be computed yet (no bars, no quote history) counts 0.5.

At every scan (once a minute) the depth lines go to that minute's best-ranked
eligible names. A watch lasts while its name stays at the top, keeping its
reads, and ends at the first scan where it doesn't: off the scanner list,
outranked, entered, or in a cooldown. Each watch's start and end, with the
reason, and each entry signal (with its imbalance mean) go to `logs/top_trade_rate_turns.csv`. The top 6 (`TTR_RANK_TOP`) are
logged every scan (`rank: ...`), and every ranked name's
parts, score and mid go to `logs/top_trade_rate_rank.csv` so the ranking can
be checked against what the stocks did next.

**Shadow ranking** (`TTR_SHADOW_RANK=1` by default; never in backtests): a second score for the same
names, logged beside the live one in `logs/top_trade_rate_shadow.csv` (its place and score, the live ones,
its inputs; `time` is the rank file's). **It decides nothing**: the depth lines go to the live ranking's best.
It is made for an algo that only buys: cost 0.35, move 0.15, uptrend 0.20, surge 0.10, activity 0.08,
scanner 0.12, and 0.10 off when the last quarter's sales were lower than a year before. *Uptrend* is the
return of the last 20 sessions in units of the stock's mean daily range x √20 (0.5 = flat or unknown), less up to 0.5
for a run-up since today's open (all of it from one daily range on). Its daily bars and SEC figures are read by a
task of its own, one name a second; a name with something missing is asked for again after 5 minutes. Until they are there, and for funds or
companies without figures, they count as unknown. It comes from a look at 393 of the algo's own buys
(2026-11-24..12-24: about 20 comparisons on the trades it was made from, most inside luck), so only later days can say
whether it is better.

The live trend part is unsigned: it dates from when the algo traded both sides (it only buys since
2026-12-28), and nothing tested predicts the *direction* of the next 30-60 s. On 20 days of 1-minute bars,
every apparent "next minute" signal from trade prices (the last bar's return,
where it closed in its range, recent gains) vanished once a one-bar gap
removed the bid/ask bounce; recorded mid momentum gave +0.02 to +0.05 with
intervals spanning zero; and a signed "rising" part made backtests worse
(−$2,279 vs −$1,473 for the rotation, 20 days). With trend + surge the
ranking backtested at −$1,128 (better in 4 of 6 seeds/edges) — within the
noise. The rank log is how to find out live.
`TTR_RANK=0` brings back the plain rotation (least recently watched first, a
minute each).

Each watched book is read every second:

    imbalance = (B - A) / (B + A), level i weighted 0.6^i, top 5 prices per side

When the mean of the last 5 reads is at least 0.6 (`TTR_ENTER_IMBALANCE`) and
the latest is at least 0.45 (`TTR_ENTER_LAST_MIN`) on the same side, it enters
at once: **it buys on bid pressure; ask pressure does nothing** (`TTR_SHORTS=1`: sold short, RTH only.
Off since 2026-12-28: its real shorts of 11-24..12-24 lost $1.79 each at Tiered, 386 trades, t -3.8 by
day, its buys $0.67, 387 trades; a short still held is managed to its exit), strongest signal
first. Shorts are RTH only; a short IB can't locate shares for doesn't fill and
backs off like any unfilled entry. Size and stop are worked out when a symbol's
turn starts, so the signal only needs a quote and the order. Requires a Level 2
subscription (ArcaBook / TotalView). Sizes and stops follow the "stocks in
play" research (Zarattini, Barbon & Aziz, SSRN 4729284): stops off each
symbol's own volatility, positions off dollar risk.

**The lean must be new** (`TTR_FRESH_LEAN_BELOW`, 0.25): a symbol fires only
after its 5-read mean has been seen inside ±0.25 during its turn. A book that
already leans when its turn starts is a state, not a fresh order-flow push:
low-priced stocks in particular keep one side heavier for minutes. After a
signal the symbol has to calm down again before the next one.

**Sessions.** Any of RTH, EXT (pre-market 4:00–9:30 and after-hours
16:00–20:00) and OVERNIGHT (20:00–4:00, routed to IB's `OVERNIGHT` venue until IBKR
discontinues it on 2026-12-06 and through SMART from then, `app/core/orders/routing.py`; needs
overnight permission), chosen per run: `TTR_SESSIONS=RTH,EXT` or the
checkboxes in the dashboard's Start dialog. Default RTH only. New entries stop
15 min, and positions are flattened 5 min, before the *enabled block* ends —
the real close for RTH only (12:55 on a 13:00 early-close day), 20:00 for
RTH+EXT, and positions held in a session that isn't enabled are closed.
Outside RTH, IB stops are unreliable and overnight is limit-only, so:

- entries are session-routed marketable limits at **half the dollar risk**
  behind a **0.3% spread gate**, and volatility includes extended hours (longs
  only: a short is never opened outside RTH, but one can be carried there);
- protection is software-managed off the live bid (a short: the ask) every 5 s:
  the stop, then from +0.5× stop a trail from the entry 1× stop behind the high
  (widening in tiers) — the same shape as the RTH broker exits, but it can
  slip on gaps;
- at a session change into or out of RTH the protection hands over: broker
  exits are cancelled and held in software at the same level, or a broker
  stop goes back in at the software level.

The signal has no trend, momentum, relative-volume, tape or index filter. What
remains around it is risk control:

- **Universe**: price ≥ $2 (`TTR_MIN_PRICE`); exchange-listed common stock /
  ADR / REIT / ETF (`GET /market/contract/{symbol}`). ETFs, leveraged and inverse ones
  included, are treated like any stock: the algo trades both sides, so an
  inverse ETF is just another book. No OTC/pink listings, whose thin books gap
  through stops. The guard runs before the ranking, so a name that can't be
  traded never takes a top place.
- **Open positions**: no cap. The $30 daily loss limit applies to live
  accounts only: when the backend's `/health` reports `paper_trading` there is
  none (an account whose mode can't be read counts as live). It counts
  realized P&L only, so it doesn't limit open risk. It's read from today's
  fills before each scan, so a restart can't reset it, and it includes manual
  closes of the symbols this algo traded.
- **Costs**: an entry is skipped when its round-trip fees exceed 40% of its risk
  (`TTR_MAX_FEE_RISK`, at `TTR_FEE_PER_ORDER`, default $1), and half isn't sold
  at the mini profit unless that sale earns back its own fee.
- **Session changes**: no new entries in the last 5 min before any session
  change, as well as 15 min before the enabled sessions end.
- **No chasing**: a spread above 0.4% backs the symbol off for 5 min; an entry
  that doesn't fill, for 15 min.

These are re-checked when a signal fires, not just at the scan.

Every closed trade appends a row to `logs/top_trade_rate_journal.csv` (kept
across runs; when the columns change the old file is kept as `.bak-<timestamp>`): side (long / short), entry features (imbalance mean and last read, vol, spread,
category), real exit price and commissions from
`/orders/executions`, net P&L, the result in R, max favorable / adverse
excursion in R (from 1-min bars plus the exit price, skipping the entry and
exit minutes), hold time and exit reason (stop / breakeven-stop / trail / flip
/ eod / session-end / flatten for Stop & flatten / manual when the last exit fill
wasn't this algo's order; a broker stop that fills more than half the stop distance on the profit side of
its initial level is labelled by its fill: IB moved it between two position reads, the ladder's breakeven-stop
or IB's trail). Daily P&L and the loss limit use these real, after-fee numbers. Use the
journal to tune thresholds from data. Exits the algo makes itself wait up to
3 seconds for their fills, so these numbers are real rather than estimates.

Open trades are saved to `logs/top_trade_rate.open.json`. A trade that closes
while the algo is stopped (a broker stop, or a manual close) is journaled on
the next start with reason `closed_while_stopped`, and doesn't count toward
that run's daily P&L. Without fills from today's executions its row is marked
`pnl_source=approx`, with the exit time being when the close was noticed.

Longs and shorts run the same exits, mirrored: for a short, "+0.5× stop" is
price below the entry, "sold" is bought back, and the trail follows the low.
Per position, all brackets are multiples of a vol-scaled stop width
(1.5 × realized 30-min vol, clamped 0.8%–2.5%); shares = $12 risk / stop
distance, capped at $1,500 notional:

- **Exit ladder X5 (default since 2026-12-03, `TTR_EXIT_LADDER=0` = the exits below):**
  in RTH with broker stops, three steps that only ever tighten the stop. (1) Once the price
  is 0.05 R past the all-cost break-even line, the stop moves to that line: the entry
  bracket's IB adjustable stop does it at its trigger (a plain stop move, no trail). (2) At
  +0.5 R past entry the stop locks +0.25 R (or stays at break-even if the costs reach past
  that). (3) From +1.5 R a trail 0.5 R behind the price, widened in the `TRAIL_TIERS` from
  the 3.3 R tier (1.33 R, 2 R, 2.66 R); each trail starts at the stop it replaces at the least
  (IB's `trailStopPrice`), so one placed after a retrace never sits below the lock. Step 1's level is the one the entry sent IB (off the limit price), which the lock never goes
  under. Steps 2 and 3 are software moves: cancel, then place;
  a refused move puts the previous stop back. Positions adopted after a restart start from
  the stop IB holds. Outside RTH (software stops) the ladder below still applies. Why: on the
  algo's real trades of 11-27..12-03 (5-second replays, 92 trades) it beat the exits below by
  +0.068 R a trade (paired t 1.32) and gave back 15% of the peak profit instead of 37%.
- **+0.5× stop — the trade can no longer lose** (the exits before X5): the position is protected
  from breakeven. By default IB does this itself: the entry bracket's stop is
  an IB *adjustable stop* that IB converts at +0.5× stop into a trailing stop
  starting at break-even **after all costs** (both commissions, half the
  quoted spread at entry, 2 bp slippage; `app/core/orders/costs.breakeven_stop`) and
  trailing 1× stop width behind the high. When the costs reach past +0.5×
  stop (a 1-share position), IB converts later, just past them. A **short**
  converts as soon as price is a tick past the all-cost line
  (`TTR_SHORT_BE_AT_COST`, default `1`; `0` = the +0.5× rule): a 5-s replay of
  ttr's real shorts of 12-02..12-08 netted +0.159 R per short more (t 3.38,
  120 shorts), with its tune days 11-24..12-01 at +0.190 R. Its take-profit,
  when the scale-out is on, stays at +0.5×; the software ladder below
  keeps +0.5× for both sides. With the X5 ladder on, shorts take its
  0.05× break-even step instead. A short signal on a name under SEC Rule 201
  (`GET /market/ssr`; unknown counts as restricted) enters nothing
  (`TTR_SKIP_SSR_SHORTS`, default `1`): on ttr's real shorts at Tiered those
  netted less than the rest on 11-25..12-04 and summed $-9.57 over 14 on
  12-07..12-11. No
  5-second polling delay and no cancel/replace window without a stop.
  `TTR_NATIVE_EXITS=0` (or a partial entry fill, or a rejected stop) falls
  back to the software ladder: ratchet to the same all-cost break-even,
  graduate to a trail at +1× stop. A trail never sits worse than that
  break-even once the price is past it (before that: never worse than the
  entry).
- **Scale-out (off by default)**: `SCALE_OUT_FRACTION = 0.5` also banks half
  at +0.5× stop — a resting take-profit limit joining the stop's
  reduce-on-fill OCA group once the entry fills (it can't be a bracket child:
  TWS resizes those to the full quantity), or sold at the bid by the software
  ladder. Backtests lost less without it: it halves the winners and its $1
  order fee is a third of its gain at $12 risk.
- **Further out**: the software widens the trail in stop-width tiers as it
  runs (clamped 0.5%–4%), cancelling any still-resting take-profit first.
- **Flip exit** (off by default; `TTR_FLIP_EXIT=1` turns it on): up to
  `TTR_FLIP_LINES` (2) of the depth lines read the books of held positions,
  those in profit first. The lean must be strong but needn't last as long as
  an entry's: a 3-read mean against the position of at least 0.5
  (`TTR_FLIP_IMBALANCE`) with the latest read at least 0.35
  (`TTR_FLIP_LAST_MIN`). When it fires and closing at the far touch would
  keep more than `TTR_FLIP_MIN_PROFIT` after both commissions, its exit orders
  are cancelled and it is closed at once (journal reason `flip`).
  Losing positions are left to their stops. It trades far more often for
  small wins (average win about $2 against $8 without it), and each early
  close frees the symbol for another entry and two more commissions. Over the
  20 days of bars it roughly doubled the simulated loss at book edges of 0,
  0.1 and 0.2, in both halves of the dates (-$1,764 vs -$1,021 at edge 0;
  -$1,621 vs -$742 at 0.2), and requiring a $5 or $15 profit only got part of
  that back. The one day of recorded books measures an edge near 0
  (`python -m backtest edge`), so it is off until recordings show otherwise.
  The lines it uses are taken from the scan.
- **No time stop**: a position rides its stop / trail however long it takes,
  until the end-of-day flatten.
- **Short time stop (ST10, `TTR_SHORT_TIME_STOP`, default 600 s; 0 turns it
  off):** a short that hasn't reached the break-even arm
  (+0.5 x stop; under the X5 ladder too, though its break-even step comes earlier) within the limit is closed (journal reason `time`). Why: the
  book lean shows no direction past ~10 min for either side, and shorts held
  against the scanner names' up-drift ran into their stops (11-24/25: 1 win in
  28 shorts). A 5-s replay of the rule on the real shorts: +$171 on 27 trades,
  positive on each day, stable at 5-20 min; on longs it loses. It passed its
  pre-registered forward judge (paper, 12-02..12-08, 5 RTH days): +$165.91 over
  120 shorts against no short time stop, better on 4 of the 5 days.
- **A time / flip close that fails** puts the protective stop back. If the close
  found no position (the backend answered 404: a broker exit filled first), the
  algo re-reads positions and sizes that stop to the shares still held, or places
  none when the account is flat; the next positions read books the exit. A
  full-size stop on a flat account would open the reverse position if it filled.
- Cooldowns are asymmetric: 10 min after a losing exit (regime likely
  turned), 5 min after a winner (trends that paid once often continue).
  They are kept in memory, so a restart clears them.

Flat by 15:55 ET.

### `soxl_after_fall_algo.py` — SOXL after a falling day (holds overnight)

Since 2026-12-28 (`SOXL_RULE=after_fall`, the default). The morning after QQQ closed more than 0.6% lower, the
algo looks at SOXL once, at 10:00. If SOXL stands above its own 9:30 open it buys ~$1,000 of it and keeps it
overnight. It sells at the next session's open, or a day later each time QQQ fell more than 0.6% again. It never
buys SOXS. About 30 trades a year, most of them one night long; five quiet weeks happen.

Why it should pay: after a falling day funds with a fixed risk and leveraged holders sell because they must. A
firm first half hour says that they are done, and whoever carries a 3x fund through the night is paid for it.

| Days | Trades | Before costs, a trade | A day after costs (Tiered, $1,000) |
|---|---|---|---|
| 2010-10..2018 (SOXX x 3) | 169 | +1.27% | +$0.91 |
| **2019-01..2024-10, not looked at while the rule was found** | 186 | +1.13% | **+$1.20** (t 2.0), each year positive |
| 2024-11..2026-08, where it was found | 50 | +3.90% | +$4.20 |
| 2026-09..2026-11, checked afterwards | 9 | -2.14% | -$3.29 |

The rule was picked from some 6,400 tested lines, so the third row flatters it. The old rule lost $6.31 a day in the
third row's days and $5.35 in the fourth's.

**The risk is the night.** SOXL opened 17 to 22% lower four times between June and November 2026: $170 to $220 on $1,000,
far past any stop. The worst stretch of 2019-24 was -$455.

Stops: the algo's own at 8% under the entry, in every session it can trade, and the disaster stop below. A stopped day is
over; the next look is the next morning's. A restart needs no file: the day's fills say whether it bought today. When
QQQ's closes or SOXL's bars can't be read nothing is bought, and a position is sold at 9:45 instead of 9:30.

`SOXL_RULE=momentum` runs the rule it replaced: one momentum read on SOXL drives the pair (bullish: SOXL, bearish: SOXS,
neutral: flat) in all sessions, with 1.5% in 6 minutes to enter, 0.2% against to stay, a 30-minute minimum hold and
a 3% stop. It lost in every out-of-sample test. When SOXL's bars are missing, too few or more than 5 minutes old, its
regime is unknown: nothing is opened or flipped.

Disaster stop (off in the script; on at 10% in the dashboard's pinned `run_env`, `SOXL_DISASTER_STOP_PCT=0.10`): a
GTC stop-limit resting at IB 10% under the entry, its limit 2% further down
(`SOXL_DISASTER_LIMIT_PCT`). It covers the position while this process or the
backend is down, 04:00-20:00 (IB ignores `outsideRth` on a plain stop, so it is
a stop-limit; not the overnight session). It is cancelled, and the cancel
confirmed, before every software exit; if the cancel doesn't land the algo
doesn't sell (two sells could go out) and retries. A stop filled at IB starts
the cooldown. A restart keeps the one still working, or replaces one that no
longer fits once IB has confirmed its cancel. Evidence for the old rule at 6% (2026-11-25): replayed on
2026-04..11 with real quotes, 6% fired on 0 of ~900 trades; a 5-hour outage's
1st-percentile loss fell from -13..-20% to about -6%. One paper test: the
stop-limit triggered 71 s after a trade at its trigger on a thin evening, and
a fall through both prices leaves it unfilled. When the algo stops without
flattening the stop stays at IB: cancel it before closing the position by
hand, or it would sell shares that aren't held.

### `opening_range_breakout_algo.py` — ORB (RTH, morning only)

Builds each symbol's 9:30–9:45 opening range (`ORB_SYMBOLS`, default
TSLA/NVDA/AMD/META/QQQ/SPY), then buys the first close above the range high
confirmed by volume (≥1.2× the range's average bar volume). Sizing is from
fixed dollar risk (default $15) with the stop at the range midpoint, capped
at $1,500 notional. Ladder: break-even at +1R (after all costs: both
commissions, the exit's half-spread and 2 bp, `app/core/orders/costs.breakeven_stop`;
it waits while the price hasn't cleared them), trailing (one R wide) at +2R.
One attempt per symbol per day, saved in `logs/orb.day.json` so a restart keeps
it (without the file, today's ORB buys in the fills stand in); entries end 11:30; flat by 15:55 (a close that
fails puts a stop back at once and is retried next cycle; the algo stops acting
at 16:00, so a position still held then keeps that stop overnight). Ranges
outside 0.15%–3% are skipped (too tight = noise stops, too wide = news risk).
The paper forward test runs nine symbols (twenty until 2026-12-28; the other eleven went to low-close rebound); the dashboard's Start sets them
(`run_env` in `algo_service.ALGOS`), the script's own default is still six.
The $40 daily loss limit reads today's realized P&L from the fills (after
fees, `utils.fills.realized_today`, so it survives a restart), keeping the
lower of that and the run's own exit estimate while a commission report is
still on its way. The exit log line is the estimate (last position price,
before fees): on 2026-11-23 it said -$8.65 for a stop that really lost
-$12.71.
Each 15:55 close reads the symbol's quote first, only so the backend has a
streaming line to stamp the order's arrival quote from (`python -m backtest
execq` then measures the exit's cost; without it 4 of the 5 closes of
11-30..12-04 had none). The close goes out whatever the read returns, as in
gap continuation.

Scan universe (research option, off by default): `ORB_UNIVERSE_SCAN=SCAN_stVolumeVsAvg5min_DESC`
(any IB scan code) replaces the fixed list with the scan's top
`ORB_UNIVERSE_TOP` (20) at 09:46, filtered like the Scan Recorder (price >
$5, average volume > 1M, market cap > $1B, common stock), on the
"stocks in play" finding (Zarattini/Barbon/Aziz 2024). 09:46 so the live
list and a backtest on the recorder's 09:45 snapshot agree. No entries until
the list is in; a restart adopts every long the ledger says ORB owns.
On a restart each adopted long keeps the stop or trail ORB already has working
at IB (a trail first, else the highest stop; any other ORB exit stop on it is
cancelled), and its price restores the ladder state: below the entry it is the
initial stop (R), at or above it the break-even ratchet is done. Only a
position with none gets a new stop, 1% under its average cost.
Backtest it on recorded days (`--set UNIVERSE_SCAN=...`, bars from `fetch
--scans`); its test is pre-registered in the research log and needs about 15
recorded days.

### `vwap_breakout_algo.py` — index-ETF breakout with a VWAP stop (RTH)

The name is history: until 2026-12-25 it bought dips below VWAP, which earned
nothing before costs. Now it goes **with** the move. Every 30 minutes from
10:00, for each of `VWAP_SYMBOLS` (default SPY/QQQ; IVV/DIA/QQQM on paper):

- **Usual range**: the mean move from the open at this time of day over the
  last 14 sessions, added above the higher and below the lower of today's open
  and yesterday's close. Fewer than 14 sessions: no trade.
- **Entry** (last look 15:00): the minute that has just closed is above the
  range and above the session VWAP: long; below both: short. ~$5,000 a trade:
  at $1,000 the least commission alone costs more than the rule earns.
- **Stop**: at VWAP, at the broker from the first fill. Each later look moves
  it to the VWAP of then, only ever closer; a close beyond it is sold at once.
- **Out** 5 minutes before the close. A later look may enter again.

About two thirds of the trades end at the stop, a few long days pay for them:
expect many small losses. A look that can't be read within 3 minutes (no bars,
data not live) is skipped. No new entries after -$200 on the day.

### `gap_continuation_algo.py` — overnight-gap continuation (RTH, one pass a day)

At 10:00 it reads the overnight gap (today's open vs the previous close, daily
bars) of the TOP_TRADE_RATE scanner names (up to 50; or `GAP_SYMBOLS`) and
sells the 5 largest gap-**downs** (`GAP_TOP_N`) of at least 1% **short**. The
gap-ups are left alone since 2026-12-25: bought in the gap's direction, as the
algo did until then, they lost (`GAP_LONGS=1` buys them again, `GAP_SHORTS=0`
turns the shorts off). Names it cannot trade (spread above 0.3%, price under
$5, no fill) are replaced by the next in the ranking, up to twice the target
count. Each position is a fixed $1,500 (`GAP_NOTIONAL`) with a broker stop
three 14-day ATRs from entry (`GAP_STOP_ATR`; one ATR until 2026-12-25), and
everything is closed in the closing auction. On 1,218 days of 2022-26 this came
out even, against about -$4.60 a trade for the old rule; single trades can lose
more than before, because the stop is wider. One entry pass a day: started after 10:30
it does nothing until tomorrow. The pass is saved in `logs/gap_continuation.day.json`,
so a restart in the window doesn't run a second one (without the file, one of its own
fills since 10:00 today stands in).

Any position still held after the close (a 15:55 close that failed, or one the
auction left) has its close resent every cycle, overnight included, until a
positions read shows it flat; it is booked only then, since an after-hours
close is a marketable limit that can rest unfilled. A positions read that
failed books and sends nothing, and nothing is sent while the market is
closed (weekends, holidays). A position adopted on a restart outside RTH is
closed the same way.

Each 15:55 close reads the symbol's quote first, only so the backend has a
streaming line to stamp the order's arrival quote from (`python -m backtest
execq` then measures the exit's cost; without it 16 of the 17 closes of
11-30..12-03 had none). The close goes out whatever the read returns.

No leveraged or inverse products (`GAP_SKIP_LEVERAGED`, default on since 2026-12-15): at the
10:00 pass a candidate that IB describes as an ETF / ETN with a leveraged or inverse long name
(`2X`, `3X`, `ULTRA`, `SHORT`, `INVERSE`, `BULL` / `BEAR` ...) is passed over for the next gapper. They
gap with their index, so a basket of them is one market bet several times over. On the 15 recorded
scan days 11-24..12-15 (backtest, Tiered) the filter lifted the mean daily net from -31.34 to -22.69,
cut its sd from 211 to 140 and the worst day from -443 to -297, with and without 11-24/25.

Rule 201 skip (tested, off by default): `GAP_SKIP_SSR_SHORTS=1` skips a
gap-down short whose symbol is under SEC Rule 201 at the 10:00 pass, or whose state is
unknown (`GET /market/ssr`), and tries the next candidate, as for a wide spread. Most of
the largest gap-downs open more than 10% down and trigger the restriction at once; IB
then works the short above the bid. Longs are never asked about. It stays off: on paper
2026-12-14..23 the 7 restricted shorts made $163.50 at Tiered, although they cost more to enter,
while the 9 others lost $294.15. A handful of trades: it says the skip didn't help, not that
restricted shorts are better.

Profit protection (research options, off by default; for the pre-registered test on the
recorded scan days): `GAP_BE_ATR=a` makes each bracket's stop an IB adjustable stop that
moves to break-even after all costs once the position is `a` daily ATRs in profit (no trail;
the half-spread is the entry's). `GAP_BASKET_GIVEBACK=g` watches the day's positions as one
basket: its open P&L at the mid, net of both commissions and the exit's half-spread, arms
once it reaches `GAP_BASKET_ARM` (0.5) x the basket's summed stop risk, and then every
position closes when the basket falls to (1 - g) of its peak. It acts only on live data and a
quote for every position.

Closing-auction exit (on by default, `GAP_EXIT_MOC=0` = the 15:55 close; on in its paper `run_env` since 2026-12-12 and
in the script since, after it netted +$0.075 a trade more than the 15:55 close at Tiered on the recorded scan days
11-25..12-11): it puts
each entry's stop in an explicit OCA group of type 3 (reduce without block: IB rejects
an MOC in a blocking group, "Invalid OCA handling method", as all 5 were on 12-14, the
first day it ran; they closed at 15:55) and, at 15:45 (close-shifted), sends
a market-on-close order for the position into that group (`POST
/orders/on-close`): the auction fills it at the official close without paying
the spread, or the stop fills first and cancels it. A position whose MOC was
refused or cancelled (or that has no known OCA group, e.g. after a partial
entry fill) still closes at 15:55; one the auction left is closed in the
after-hours session from 2 minutes after the close. A restart adopts a working MOC and the stop's
group. The backtester fills MOCs in its simulated auction; the forward test's
paper auction fills are IB's simulation.

Scan universe (research option, off by default; the algo has no edge in its backtests):
`GAP_UNIVERSE_SCANS=HIGH_OPEN_GAP,LOW_OPEN_GAP` (any IB scan codes) replaces
the scanner names with the top `GAP_UNIVERSE_TOP` (20) of each scan,
market-wide and filtered like the Scan Recorder's gap jobs (price > $5,
average volume > 1M, market cap > $1B). The 10:00 pass sees the recorder's
09:46 snapshot, so a backtest on the recordings (`backtest run
gap_continuation --set UNIVERSE_SCANS=HIGH_OPEN_GAP,LOW_OPEN_GAP --scans-dir
...`) trades the lists the live algo would have. If any listed scan fails (in a
backtest: wasn't recorded that day) there is no universe and no trade; a scan
that answered with no names is a real empty list. The algo's own daily-bar
gap still ranks and gates the names. This is the pre-registered revival test
of the algo on market-wide gappers (research log 2026-11-24 05:40),
due once 15 days are recorded.

The stop is a disaster stop, not trade management. Tighter stops and trails
lost most of the edge in testing, and risk-based sizing made positions so
small that the $1-per-order minimum commission ate it. So the loss on a
stopped trade is about three ATRs on $1,500 (roughly $120-$270 on these names),
and a bad day is several of those at once: size `GAP_NOTIONAL` with that in
mind.

Evidence (20 sessions of 1-minute bars, 88 symbols, 2026-10-19..11-13, of
which 17 are tradable after the ATR warm-up): the gap was the strongest of
about 30 intraday signals scanned, and the backtest made +$905 after fees on
85 trades (64% winners, profit factor 1.69, 12 of 17 days up, worst day
-$308, max drawdown $500). It was positive in both halves of the sample and
in 35 of 36 cells of a top-N x stop-width x shorts grid run on each half.
That is still only 17 days from one market regime, on symbols picked because
they are active *now*; treat it as a lead to verify on paper, not a proven
edge. Shorts earned much less than longs here (+$145 vs +$760) and caused the
worst day.

### `etf_dual_momentum_algo.py` — dual-momentum rotation (position trading)

Gary Antonacci's dual momentum (GEM) on the time-series momentum evidence of
Moskowitz, Ooi & Pedersen (JFE 2012): hold the risk ETF (default SPY vs EFA)
with the best 12-month return while that return beats T-bills (BIL), else
rotate to the defensive ETF (IEF). One position (~$2,000), decided daily in
the 15:40–15:55 window (first allocation happens immediately on startup when
flat), a 1% hysteresis margin (`DM_MARGIN`) keeps near-ties from paying two
spreads. The score is the mean return over `DM_LOOKBACKS` (sessions; default
`42,126,252` = 2 / 6 / 12 months, the best tested so far; empty = the classic
12-month return, with `DM_MARGIN=0.005`). In backtests of
daily closes both `21,63,126` at 0.5% and `42,126,252` at 1% beat the 12-month
rule on the pair traded here (Sharpe 0.54 → 0.61 / 0.68; 40 → 80 / 31 switches
in 8 years), the first by trading about twice as often; **holding the first
fund beats them in nearly every pair**.
Seven more changes were tested on 2026-12-28 (`research/judges/dm_judge.py`, R126). The best on 2003-16, deciding
monthly and holding T-bills when bonds are weak, failed on both stretches kept aside:

| A year after costs (max drawdown) | 1989-2002, mutual funds | 2017-26, SCHX / EFA |
|---|---|---|
| as shipped | 15.2% (22%) | 7.9% (26%) |
| monthly, T-bills when bonds are weak | 12.8% (20%) | 7.8% (36%) |
| holding the US fund | 11.1% (48%) | 14.4% (34%) |

**The live score leaves dividends out** (IB's TRADES bars), where these tests have them in: BIL's score is about 0,
so "beats T-bills" really asks for a gain above zero, and the two can hold different funds. Neither is clearly
better (R127: without dividends worse in 2003-16, better in 2017-26), so it is left as it is.
The same rules on IB's own daily bars (`--stage ib`, 2018-08..2026-12, IB has IEF no earlier; days already read)
agree: SCHX / EFA 7.0% a year as tested, 8.5% as live (no dividends), 6.5% for the pick. IB's SCHX bars halve on
2022-02-11 (an unadjusted split): repair it in any study that crosses that day, `data/dm_adj` included.
**No stop by design** — the absolute-momentum filter is the risk control, and
holds span months. This algo holds through sessions; do not flatten it at the
close.
A rotation sell logs `realized=`: IB's realized P&L of the sell's fills, after both
commissions (`net`; an `est.` at the fills' average against IB's average cost until IB
reports it), which `scripts/pnl_check.py` sums against the paper scorecard.

### `low_close_rebound_algo.py` — the night after a bad close (holds overnight)

After a session in which SPY closed in the lowest quarter of its range and VIX closed at 20 or more, it buys the 5 of 25
large stocks (`LCR_SYMBOLS`) with the highest 60-session beta at 10:00, $2,000 each, and sells them from the next
session's 9:30. Signals on days running sell first and buy again at 10:00. About 27 such days a year, in clusters;
the longest quiet spell of 2022-26 was 195 sessions, so silence isn't a fault.

Why it should pay: funds that must sell push the market into its close; by the next morning that is over, and whoever
carries the jumpiest stocks through the following night is paid for it. Buying the same afternoon lost money.

| Days | Trades | Before costs, a trade | A day after costs (Tiered, up to $10,000 in use) |
|---|---|---|---|
| 2012-2019, where the rule was found | 435 | +0.82% | +$3.15 |
| 2020-2021 | 435 | +0.30% | +$3.53 (t 0.7) |
| 2022-01..2026-11 | 670 | +0.65% | +$6.07 (t 2.1), each year positive |

The rule itself passed on 2022-26 before anybody had looked at those days, on 61 stocks and ten places: +$10.30 a day on
$20,000, t 2.0. This table is the smaller form that fits beside the other algos, chosen afterwards.

What an attempt to break it found (no look-ahead, no impossible fill, but):

- **It is a bet on the market's rebound, not a choice of stocks.** QQQ with the same beta (about $16,700 in one order)
  made $5.88 a day where the five stocks made $6.07.
- **It overlaps with the SOXL algo.** In 2022-26 both bought on 46 of its 134 days, and $4.26 of the $6.07 came from
  those; the other 88 days made $1.81. 84% of its purchases were chip stocks. The daily results move together loosely
  (correlation 0.35), but a bad night after a bad day hits both.
- **2020-21 is March 2020:** without that month $0.18 a day.
- **Expect about $4 a day, not $6:** this list of 25 did better in 2022-26 than most lists one could draw from the 61.

No stop by design: a 3% stop halved the gain, and a night's gap goes through any stop. The worst day of 2022-26 was
-$753, the worst stretch -$1,623. It keeps no state file: the day's fills say what was bought today, and the plan comes
from daily bars, so a restart decides the same. Until 10:05 every stock's bars must have been read (the next best
isn't the best), then 80% of them; a wide book (over 0.3%) waits until 10:30; without yesterday's SPY or VIX bar
nothing is bought.

**Size by the market's state** (off until switched on; the allocator's first part, `app/core/allocator.py`; `rsi_pullback` too). From
closes before the day: V = VIX, R = the mean of VIX / VIX3M over three sessions. CRISIS: V ≥ 35, or V ≥ 25 with R ≥ 1. STRESSED:
V ≥ 25 or R ≥ 1. CALM: V < 15 with R < 0.90. Purchases are 0.5, 1, 1.5, 1.5 times the usual size when calm / normal / stressed /
in a crisis; sales never depend on it, and without a VIX close the size is the usual one. The idea is Nagel's (RFS 2012):
buying what others must sell pays more when the market is nervous.

| 2009-09..2026-11, after costs (Tiered) | Low-close rebound | RSI pullback |
|---|---|---|
| Usual size | $18,312 | $12,713 |
| By the state | $26,470 | $13,803 |
| Average size | 1.27 | 0.86 |
| A $1,000 bought earned | $4.49 → $5.09 | $2.01 → $2.54 |
| Beats the states moved to other days | 98.6% | 98.8% |
| Worst entry day | −$753 → −$1,128 | −$2,761, the same |

**Not proven: leave it off.** At equal risk (sizes scaled so that the days swing as much as at the usual size) it gave RSI pullback +8.0% and
low-close rebound +2.7%, better than only 70.9% and 83.4% of the states moved to other days: no more than chance. The dollars above come
mostly from being larger on the wilder days. Judge any other version at equal risk. Two thirds of low-close rebound's gain is simply the larger size ($5,434 of $8,158 with the states moved to other
days); its worst stretch grows too, $2,111 → $3,157, and up to $15,000 is in use instead of $10,000. RSI pullback earns more with less
money. The days had all been read before, though never split by state, and it was the only one of six versions that held up
(for the trend algos and pairs no size by state did), so expect less than this. The cutoffs weren't fitted;
moving each of them by a step kept the gain.

### `month_end_treasury_algo.py` — month-end Treasury drift (3 days a month)

Bond index funds and insurers add duration into the month-end rebalancing, and Treasuries have
drifted up over the month's last days (Hartley & Schwarz 2019; Etula et al., RFS 2020). With T the
month's last trading day, the algo buys `METR_NOTIONAL` ($9,000) of `METR_SYMBOL` (VGIT) in the
closing auction of T-3 (`METR_HOLD_DAYS`) and sells it in the closing auction of T. Both are
market-on-close orders sent at 15:45 (close-shifted), so there is no spread to pay.

- An entry that is refused, or that the auction doesn't fill, skips the month. One entry a month,
  saved before it is sent (`logs/month_end_treasury.day.json`), so a restart never buys twice and
  still books a fill it didn't see.
- The exit always happens: if the closing order is refused or left unfilled, it sells with
  marketable limits until flat (outside regular hours only at a tight spread). A position found
  outside its holding days (the algo was down) is sold in the next regular session.
- **No stop by design.** Exit lines log `realized=`, IB's P&L after both commissions.

Evidence (regular-session daily closes, 2019-01..2026-11, 95 months, over T-bills): +14.8 bp a month
gross, sd 45, worst month -84, 7 of 8 years positive; about +$11 a month net on $9,000 at IBKR Fixed.
The idea's own test, on IEF, missed the significance it asked for, and these VGIT months were seen
before the algo was written, so only new months count. The simulator's last four months
(2026-08..2026-11) net -$39 and fill at the official closes.
VGIT and not IEF, because dual momentum holds IEF and no two paper algos share a symbol.

### `rsi_pullback_algo.py` — RSI(2) dip buying on index ETFs (multi-day)

Larry Connors' short-term mean reversion (Connors & Alvarez 2008): in the
15:50–15:57 window, each of `RSI_SYMBOLS` (default SPY, QQQ, IWM, XLK, EFA,
EWA, EWC) trading above its 200-day average whose 2-day RSI (today's price as
the last close) is under `RSI_ENTRY` (10) is bought for `RSI_NOTIONAL`
($2,000) with a marketable limit; a holding is sold in the same window once
the price is back above its 5-day average, or after `RSI_MAX_HOLD_DAYS` (10)
sessions. Sales go first; then the ETF with the lowest RSI is bought first,
until `RSI_MAX_POSITIONS` (10) are held: on a weak day nearly all signal at once.
The allocator can size it by the market's state (off as shipped): see `low_close_rebound_algo.py`.
On paper it watches 34 ETFs since 2026-12-25 (six before). **No stop by design** (entries are already down-moves); holds
overnight, typically 2–4 sessions. Restart adopts its own positions (ledger),
with the holding period restarted.

Evidence (`python -m backtest run rsi_pullback --continuous`, the 7 ETFs,
1-minute bars from 2025-11-19, $1/order):

| Window | RSI<5 | RSI<10 (default) | RSI<15 |
|---|---|---|---|
| 2025-11-19..2026-03-31 (tune) | +$494 / 21 | +$559 / 36 | +$587 / 46 |
| 2026-04-01..2026-09-30 (test) | +$482 / 19 | +$518 / 33 | +$615 / 55 |
| 2026-10-01..2026-11-17 (holdout) | −$32 / 5 | −$36 / 9 (2 open, −$33) | — |

A 5-session time exit and a 3-day exit average were positive in both halves
too. But: the data is one rising year (SPY +15%), about a fifth of the profit
is the market's drift while held, entering at the next open instead of the
close halves it, the holdout lost, and on 20 unseen large caps the rule is
roughly flat after drift. **Run it on paper only** until a longer history
(several regimes) confirms it.

### `pairs_stat_arb_algo.py` — market-neutral ETF pairs (multi-day)

Gatev/Goetzmann/Rouwenhorst pairs trading (RFS 2006) with Avellaneda & Lee's
z-scored hedged spread: per pair (default XLK:QQQ and EWA:EWC), a rolling
90-day OLS beta of log prices defines the spread; |z| ≥ 2 opens long-cheap /
short-rich at ~$1,000 per leg (equal dollars), and the trade closes on
convergence (|z| ≤ 0.5), a structural-break stop (|z| ≥ 3.5), a −$60
combined-leg dollar stop, or a 15-day time stop. A missed second leg is
unwound immediately; what that unwind leaves (no quote, a partial fill) is tracked as a
one-legged pair, closed on the next cycle or by Stop & flatten, and a restart adopts a single
owned leg the same way. A partial fill that leaves the legs
more than 15% apart in dollars is trimmed back to equal dollars. **Needs a margin
account that can short the B-side ETFs** (defaults are easy borrows). Holds
ride overnight by design and are re-adopted on restart, keeping their entry time
(`logs/pairs_stat_arb.entries.json`) so the 15-day time stop isn't restarted; a pair
adopted without a saved time starts its clock at the adoption.

Residual book (on by default, `PAIR_RESIDUAL=0` off): Avellaneda & Lee's
stock-vs-sector-ETF s-score. Once a day in 15:50-15:57 (moved by early
closes) each stock of `PAIR_RESIDUAL_UNIVERSE` (`ETF:S1|S2,...`; default 61
large caps under XLF / XLE / XLV / XLY / XLP / XLU / XLB, free of the other
paper algos' symbols) is fitted on its last 60 daily (adjusted) returns vs its
ETF's: beta, cumulative residual X, AR(1) of X, usable only if it reverts
within ~30 days; s = (X - m) / sigma_eq with today's quote mid as the close.
|s| > `PAIR_RESIDUAL_ENTRY_S` (1.5) opens the stock against its residual
(`PAIR_RESIDUAL_NOTIONAL`, $2,000), a long closes above s -0.5, a short below
+0.75, either on an unusable fit; each ETF hedge is -sum(beta x stock $) of
the stocks held after the day's orders, re-sized past 5%. The book is the
algo's owned positions, so a restart resumes it. Evidence
(a local research run, not in the repo: 20 y daily, 90 names): the pre-registered tune pick
(k 1.5, 2007-2016 net Sharpe +0.29, mostly 2008) FAILED its 2017-2025 judge
(Sharpe -0.37, 4 of 9 years positive); on paper at the user's request. The residual book shorts large-cap stocks too.

A new stock side opens only when VIX closed at `PAIR_RESIDUAL_MIN_VIX` (20; 0 = every day) or more
the session before, about one day in three; closes and hedges run every day, and without a VIX bar
nothing new opens. It was the best of six changes on 2007-2016 (`research/judges/pairs_judge.py`,
REGISTRY R119), then judged on 2017-2026 against the book without it, 61 stocks at $2,000 each:

| 2017-2026, after costs | Every day | VIX 20 or more |
|---|---|---|
| Tiered fees | -$5,454 | +$4,027 |
| Fixed fees | -$13,847 | +$508 |
| Largest fall (Tiered) | $8,569 | $5,169 |
| Trades | 3,795 | 1,581 |

Better than before, not a proven edge: t 0.68 where 2.7 would be needed after 15 tries, on stocks picked in
2026. `research/judges/pairs_pit_judge.py` (R120) asked the same on the S&P 500 as it was, 2008-2026, without those 61: +$13,020
against -$10,080 (Tiered; +$8,557 against -$24,089 at Fixed), but FAILED its own rule, since the gain doesn't survive costs
1.5 times larger (IB prices only a median 41% of the index's members there). That run charged old trades far too much: it took
fees and spreads from split-adjusted prices. With the prices really traded, on Yahoo's bars (a median 78% of the members), the
same rule meets every condition: +$27,243 against +$4,921 at Fixed (R129). On the IB data (a median 41%) it meets them too: +$15,822 against -$12,845 at Fixed, t 1.27 at Tiered (R130). The ETF pairs
made $24 in those ten years (Tiered; -$312 at Fixed), and none of four other rules for them held up, so
the dashboard starts the algo with `PAIR_ETF=0`: no new ETF pair opens, and one still held is managed
to its own exit, also after a restart.

### `turn_day_algo.py` — with a day that turns against yesterday (RTH)

`OFI_RULE=turn`, the default since 2026-12-28, on `OFI_SYMBOLS` (SOXX). Every 5 minutes from 10:30 to 15:00 (moved with an early close)
it looks at 1-minute bars and goes with today's direction, long or short, when

- the price is more than 0.6 mean daily ranges (14 sessions, gaps included) from yesterday's close,
- yesterday went less than 0.3 ranges the same way, and
- the last 10 minutes went against the day by more than 0.06 ranges: a pause.

One trade a day (today's own fills say so, also after a restart), $5,000, an IB bracket with the stop at yesterday's close, which never moves;
sold at 15:55. About 80 trades a year. It needs no Level 2 line.

The scalper it replaced lost about $2.30 a trade on paper, ~12 times a day. A research team asked whether pressure read from price and volume
by the minute lasts longer than its costs: volume said nothing, a large day that turns against yesterday did. The algo itself in the
backtester (Tiered fees, SOXX, $5,000):

| Days | Trades | A trade | A day | Without the 5 best trades |
|---|---|---|---|---|
| 2023-07..2024-11 | 113 | +$3.49 | +$1.11 | -$0.61 a day |
| 2024-12..2026-12 | 158 | +$6.87 | +$2.13 | -$0.78 a day |

Weak evidence: the rule was the best of 1,152 looked at on 2019-01..2023-06, neither stretch is significant, 2026 lost (-$278),
and the team's own final test failed in one of five conditions (its second half was below zero).

**`OFI_RULE=book`, the old rule: Level 2 microstructure scalper.**

Cont, Kukanov & Stoikov (2014): short-horizon price moves follow the
imbalance between resting bid and ask depth. Polls `/market/depth` (top 5
levels, geometrically down-weighted) every 2s on `OFI_SYMBOLS` (default SPY under this rule);
a ~30s window of persistent buy imbalance plus a microprice leaning above mid
opens a long scalp (~$5,000). Exits: +0.06% target, −0.05% software stop, an
imbalance flip, a 5-minute time stop — plus a resting −0.3% broker stop as a
disaster backstop. 40 trades/day cap, −$50 daily loss limit, flat by 15:50.
**Requires an IBKR Level 2 depth subscription** (NYSE ArcaBook and/or Nasdaq
TotalView; SMART depth aggregates whatever deep books the account has) —
without one the depth endpoint errors and the algo idles. Scalp economics:
the target must clear two commissions, so size `OFI_NOTIONAL` to your
commission tier.

### `option_regime_algo.py` — regime-driven defined-risk options (RTH, multi-week)

**No edge.** On option prices modelled from the volatility indexes (`research/judges/option_regime_judge.py`,
REGISTRY R117-R118; SPY, QQQ, GLD, TLT, $300 of risk a trade) none of seven versions made money after costs:

| 2017-01..2026-12 | trades | net | per trade |
|---|---|---|---|
| every structure below (as shipped until 2026-12-28) | 415 | -$8,292 | -$19.98 |
| bull call spreads in uptrends only (now) | 355 | -$2,402 | -$6.77 |

The second runs because it loses less, in 2009-16 too. Before costs it earns the ETFs' rise and nothing more: with
the same exposure hedged out nothing is left, so shares do the same job for less. The model matches CBOE's PUT index
(real prices) to within 5% of the premium at the money; spreads and the wings are assumptions, IWM wasn't tested.

Opens one option structure per underlying, chosen by the backend's regime
playbook (`GET /options/regime/{symbol}`): the trend picks the side and the
volatility rank picks whether to sell premium or buy it. **Only the bull call
spread is on** (`OPT_STRATEGIES`): it is the playbook's first choice or an
alternative in every uptrend, and in the other regimes the algo does nothing.

| Regime | Rich premium | Fair | Cheap |
|---|---|---|---|
| Uptrend / strong uptrend | bull put credit spread | bull call debit spread | bull call spread / long call |
| Range | iron condor | iron condor | (calendar: not traded) |
| Range in a squeeze | iron condor | long strangle | long straddle |
| Downtrend / strong downtrend | bear call credit spread | bear put debit spread | bear put spread / long put |

- **Universe** `OPT_SYMBOLS` (default SPY, QQQ, IWM, GLD, TLT): liquid ETFs
  with penny-wide option markets and no earnings gaps (the regime read can't
  see an earnings date coming, so think twice before adding single stocks).
- **Sizing by max loss.** Every structure has a known maximum loss; the
  quantity is the units that fit `OPT_RISK_PER_TRADE` ($300). The
  delta-picked strikes on a $600 ETF are $15 apart, so when one unit risks
  more than the budget the spread is **narrowed** (the further
  out-of-the-money leg moves toward the other; a condor's wings shrink
  together) to the widest version that fits, found by halving. A long option that doesn't fit
  gives way to the playbook's next strategy.
- **Entry gates**: RTH 10:00 until 30 min before the close; live market data
  and live option quotes; no preview warnings (wide markets, estimated
  greeks, near expiry); crossing cost (mid to natural) at most 15% of the
  premium; reward:risk at least 0.20 for credit and 0.50 for debit spreads;
  round-trip fees at most 15% of the profit target.
- **Portfolio caps**: one trade per underlying, `OPT_MAX_OPEN` (4) trades,
  `OPT_MAX_TOTAL_RISK` ($1,200) of summed max loss, `OPT_MAX_NEW_PER_DAY` (2),
  no new trades after `OPT_DAILY_LOSS_LIMIT` ($300) of realized loss, no
  re-entry on an underlying the day its trade closed, and never on an
  underlying that has option positions the algo doesn't own.
- **Execution**: all legs as ONE combo limit order, so a spread is never
  half-filled into a naked leg. The limit starts 25% of the way from the mid
  to the natural price; after 2 minutes unfilled it is cancelled and the
  next attempt (30 minutes later, from fresh quotes) concedes 50%.
- **Exits** (every minute, only on live quotes): profit target at 50% of max
  profit (long options: +100% of the debit); stop at a loss of 50% of max
  loss, confirmed on two consecutive marks; time exit `OPT_EXIT_DTE` (10)
  days before expiry; regime flip (a bullish spread in a downtrend, a condor
  in a strong trend). Closes send the reversed legs as one order and concede
  more each retry (stops start halfway to the natural and go to it).
- **State and recovery**: the algo keeps its own trade book,
  `logs/option_regime.trades.json` (legs, quantity, entry, risk, working
  order, today's counters), written on every change — a restart resumes
  exactly where it stopped, including orders still working. Each cycle the
  book is reconciled with the broker: a trade whose legs are gone (closed by
  hand, exercised, expired) is dropped; fewer units held means fewer units
  managed; a trade that lost a leg is unwound leg by leg, short legs first.
  It does **not** use the share ownership ledger (that is keyed by stock
  symbol), so its trades don't appear as "owned" on stock positions; find
  them in the dashboard's Options → Positions tab and by the `algo ·
  option_regime` source on orders and fills.
- **Stop / flatten**: Stop leaves the positions open with **no broker-side
  stop** (their loss is capped by the structure itself); nothing manages
  targets, stops or the time exit until the algo runs again, so don't leave
  it stopped into expiry week. Stop & flatten cancels working orders and
  closes every trade at the natural price (regular hours only).
- **Journal**: each closed trade appends to `logs/option_regime_journal.csv`
  (strategy, legs, regime at entry, entry/exit net, P&L after estimated
  fees, R multiple, days held, exit reason).
- **Requirements**: options trading permission for spreads (IBKR level 2+;
  long options only need level 1) and an options market-data subscription
  (OPRA) — without live option quotes every entry is skipped.

### `agent_desk_algo.py` — Claude reads the news (RTH, held 1 to 10 days)

A language model decides here: it reads a piece of news about a stock, trades it or passes, and reviews
each position once a day. Code keeps the limits ($100 risk and $2,000 a position, 5 positions, 3 new ones
a day), the stops (GTC, at the broker) and the last day, closed at 15:50. **Paper accounts only**: the
backend refuses its orders on a live one.

The news is filings with the SEC, collected every minute (`SEC_USER_AGENT`): 8-Ks of US companies, 6-Ks of
foreign ones, and stakes over 5%.

**In development.** It has no backtest and no evidence of an edge. How it works, its limits, its cost and
how to test it: [agents/README.md](../agents/README.md).

- Its positions and their reasons are in `logs/agent_desk.book.json`, written before each order goes out,
  so a restart finds them again.
- Exit lines log `realized=`, IB's P&L after both commissions.

### `news_algo.py` — results or guidance the market likes (every session, held three sessions)

What paper runs (`NEWS_RULE=drift`, pinned in its `run_env`). It reads the backend's news feed: a results filing
(SEC 8-K) of **any** listed company, or a results / guidance headline of a watched name. 15 minutes later, overnight included (news on a shut market: 15 minutes after it opens), if the stock has risen against SPY by a quarter of its usual daily range since before the
news, it buys about $1,000. Long only; $5+ and $20M a day traded; at most 25 positions; never a stock another algo is
pinned to or one already held. A stop 10% under the entry rests at the broker (a GTC stop-limit, 2% of room, which IB works 4:00-20:00; overnight the price is
watched while the algo runs), and the shares
are sold at 15:55 on the third session after. Outside 9:30-16:00 it enters and sells with marketable limits. Positions and their entry day are in `logs/news_sentiment.open.json`.

**No edge.** Buying outside 9:30-16:00 has no test behind it. On an unseen year (2025-07..2026-07, 150 stocks, results filings) it lost $2,438 on 261 trades
(-$9.34 each) where the rule before made $3 on 50 trades. It runs on paper to be improved. The backtester has no
news feed, so it can't run this rule; `NEWS_RULE=quick` or `trail` run the earlier ones.

### `release_reader_algo.py` — Claude reads results releases (pre-market, RTH, after hours)

Claude reads the results release of a stock that jumped and takes a side until the next close, or stays out. A side is
traded: up to $1,000 a position, any number of them, a stop 3 daily ranges away, closed at 15:50 of the day
the call was about. A call made in the evening is held overnight, when no stop works. **Paper accounts only.** No
evidence of an edge yet; every call is scored, traded or not (`scripts/agent_scores.py`). Hours, limits and
orders outside the regular session: [agents/README.md](../agents/README.md#the-release-reader-results-read-traded-on-paper-and-scored).
Its positions are in `logs/agent_releases.book.json`. It costs up to $1 a day (`AGENT_DAILY_USD`, shared with the agent desk).

### `tools/book_recorder.py` — Level 2 recorder (07:00-09:28 and RTH, no trading)

Not a strategy: it places no orders and owns nothing. It saves the live book
of the top-trade-rate names once a second (3 symbols at a time, rotating
every 5 minutes) to `backend/backtest/data/book/<date>/<SYMBOL>.csv`, so that
`python -m backtest edge` can measure whether book imbalance predicts the
next move — the assumption (`sim.edge`) every top trade rate backtest rests
on. See `backend/backtest/README.md`, "Measuring the real edge".

It uses the account's 3 depth lines. Stop top trade rate (and order flow with
`OFI_RULE=book`) while it records, or split the lines (`TTR_DEPTH_LINES=2`,
`REC_DEPTH_LINES=1`). It pauses outside these hours and while market
data is not live. Before the open it records 3 books at a time into `book_pre/`
(names from HOT_BY_VOLUME when IB leaves the top-trade-rate list empty) and gives
the lines back at 09:28. Settings: `REC_PRE_FROM` (07:00; empty = off),
`REC_PRE_DEPTH_LINES` (3), `REC_PRE_DIR`, `REC_WATCH_SECONDS` (300), `REC_FOLLOW_SECONDS`
(180), `REC_DEPTH_LINES` (3), `REC_SYMBOLS` (a fixed list instead of the
scanner), `REC_DIR`.

### `tools/quote_recorder.py` — quote recorder (every session, no trading)

Not a strategy: it places no orders. Every 5 s it saves `/market/quote`
(bid, ask, last, data type, live) for a few symbols to
`backend/backtest/data/quotes/<date>/<SYMBOL>.csv`, around the clock, so
`python -m backtest spreads` can check the simulator's spreads before and
after the session and overnight, where they were never fitted. A row the
backend couldn't fill is still written (`data_type` = `error`), so a gap
reads as a gap. It holds one quote line per symbol. Settings: `QREC_SYMBOLS`
(SOXL,SOXS,SPY,QQQ,TSLA,NVDA), `QREC_SECONDS` (5), `QREC_DIR`. Its
recordings can't be re-fetched from IB: back them up.

### `tools/memory_recorder.py` — memory recorder (no trading, no IB)

Not a strategy: it places no orders and doesn't talk to the backend. Every
minute it saves the machine's free memory and swap, and every process holding
at least 300 MB, to `backend/backtest/data/sysmem/<date>/` (`system.csv`,
`processes.csv`): footprint (macOS `top`: compressed memory included) and
resident size, CPU, run time, its lineage (`pycharm>zsh>python`: who started
it) and its command line (cut to 200 characters, home folder as `~`, values
after token / key / password flags masked). While less than 25% is free it
samples every 10 s and logs the top holders once. `python -m backtest memory
DAY [--at HH:MM]` prints the tightest sample and what held the memory then.
Started after macOS ran out of memory on 2026-12-02 08:02 with nothing to say
which program had started the 3-5 GB Python processes.

The samples are not kept: after midnight it posts each finished day's summary
to Discord (the notifier's webhooks in `.env`): one `#highlights` line on a
quiet day (lowest free memory, the programs with the highest peaks), or, if
memory got tight, a line per tight spell to `#alerts` with what held the
memory then (`Python x13 57.1 GB (PyCharm>zsh>python)`). Without a webhook the
run log carries it; a refused post is retried every 15 min. Reported days older
than the last 3 are deleted (unreported ones after 10), and the folder is never
backed up (`state` in the data catalogue). Settings: `MEMREC_SECONDS` (60),
`MEMREC_TIGHT_SECONDS` (10), `MEMREC_TIGHT_PCT` (25), `MEMREC_MIN_MB` (300),
`MEMREC_KEEP_DAYS` (3), `MEMREC_DIR`.

### `tools/tick_recorder.py` — tick recorder (no trading)

Not a strategy: it places no orders. Every 2 s it reads the backend's live
tick-by-tick stream (`GET /market/ticks/{symbol}`) for SPY and QQQ and appends
every quote change and every print to
`backend/backtest/data/ticks/<date>/<SYMBOL>_quotes.csv` (ts, bid, ask, sizes)
and `_trades.csv` (ts, price, size, exchange, conditions, unreported). The
5-second quotes and 1-second books can't test lead-lag between names or a
passive order's queue position; IB's historical ticks can't be paged for a day
(1,000 ticks cover 1-2 s of SPY quotes). IB allows 5 tick-by-tick requests per
account and a symbol takes 2, so the backend streams at most 2 symbols
(`IB_MAX_TICK_STREAMS`, 4): a third is a 503. A stream nobody reads for 60 s
is cancelled; the backend buffers 50,000 ticks per symbol, so a recorder
restart loses only what arrived while it was down (`dropped` is logged).
Settings: `TREC_SYMBOLS` (SPY,QQQ), `TREC_SECONDS` (2), `TREC_DIR`. Its
recordings can't be re-fetched: back them up. Expect a few hundred MB a day
(SPY alone sends hundreds of quote changes a second): `scripts/after_close.sh` converts every
finished day, to Parquet when pyarrow is installed (`pip install -r requirements-research.txt`;
times as integer milliseconds and prices as integer 1/10,000 units, delta-encoded, each value
verified against the CSV before it is removed; on recorded quotes about 3x smaller than gzip) and
to gzip otherwise (about 4-5x smaller than the CSV). `backtest.recordings.ticks.read` opens any form.
A day is converted (and then copied to S3) once its New York date is over and its files were idle for
5 minutes, by `scripts/tick_close.sh` run daily after midnight (00:30): the rule uses the file's date,
not the session hours, so it holds when trading hours change (the 23-hour sessions planned from
December 2026 would put ticks into the late evening and overnight files; nothing here needs to change).

### `futures_trend_algo.py` — futures trend, in shadow (no orders)

Each evening after CME's close (17:30 ET) it works out what daily long/short trend on eight micro
futures (MES, M2K, 10Y, MGC, SIL, MCL, M6E, M6A) would hold with USD 170k, and logs it: contracts
held, trades at the next open, and P&L after costs since 2026-12-28 (`FTREND_START`;
`FTREND_CAPITAL`). **It places no orders.** The rule failed its test on 2011-2026 full-size history
(+0.44% a year, t 0.60 against 2.13); several markets' contracts are too big for this capital and
mostly round to zero. 10Y is quoted in yield, so "long 10Y" means the note falling.
Each day's decision is written once to `backtest/data/futures_shadow/<day>.csv` (never rewritten: the
log's past can move when IB revises a bar). Incomplete data is asked again every 30 minutes, four times
in all.

## When to turn algos on and off

The algos gate themselves by session, so the simplest operation is to **leave
them running continuously**: outside their windows they idle, and daily state
(P&L limits, one-shots, cooldowns) resets on the next session.

If you start/stop them manually:

- **Turn on** before the session you care about — ideally a few minutes before
  9:30 ET. ORB and VWAP rebuild their session state from historical bars, so a
  late start mid-morning still works (ORB takes no entries after 11:30).
- **Turn off** after the 15:55 flatten completes and the log confirms flat.
  SOXL/SOXS and low-close rebound (they buy at 10:00 and sell at a later open, so they must
  run then), dual momentum, RSI pullback and pairs are the exceptions — they hold across
  sessions by design; killing their process just pauses management until the
  next start re-adopts the positions.
- **Option regime** also holds for weeks: keep it running through the life of
  its trades (see its section) — it is the only thing watching their targets,
  stops and expiry.
- **Do not kill an algo while it holds positions.** The broker-side stop
  survives, but the software management (breakeven/trailing ratchets, time
  stops, the 15:55 flatten) dies with the process — and protective stops are
  DAY orders, so an abandoned position goes into the close with an expiring
  stop. Flatten that algo's symbols first (`POST /positions/close/{symbol}`)
  and cancel its stops. Avoid `close-all` / the frontend's exit-all while other
  algos run: it also liquidates their holdings (e.g. the dual-momentum ETF,
  open pairs) and leaves their resting stops live against flat positions.
- **Holidays** are handled: the shared session calendar
  (`app/core/market_calendar.py`, re-exported by `utils`) treats NYSE
  holidays as CLOSED, so the RTH algos idle. The holiday / early-close tables
  are hardcoded through 2027 — extend them each year.
- **Early-close days** (day after Thanksgiving, Christmas Eve): the calendar
  ends RTH at 13:00 ET, so the algos stop managing positions then — but their
  15:55 flatten never fires. Don't run the RTH algos those days, or flatten
  manually before ~12:55.
- Days with a scheduled open shock (CPI, FOMC) are reasonable manual skips
  for ORB — the opening range on those days is news, not structure.

## Environment variables

| Variable              | Default                     | Used by       |
|-----------------------|-----------------------------|---------------|
| `BACKEND_URL`         | `http://localhost:8000`     | all           |
| `ORB_SYMBOLS`         | `TSLA,NVDA,AMD,META,QQQ,SPY`| ORB           |
| `ORB_UNIVERSE_SCAN`   | empty (use `ORB_SYMBOLS`)   | ORB           |
| `ORB_UNIVERSE_TOP`    | `20`                        | ORB           |
| `VWAP_SYMBOLS`        | `SPY,QQQ`                   | VWAP          |
| `GAP_SYMBOLS`         | empty (the scanner's names) | gap continuation |
| `GAP_TOP_N`           | `5` (positions a day)       | gap continuation |
| `GAP_LONGS`           | `0` (`1` = also buy gap-ups) | gap continuation |
| `GAP_STOP_ATR`        | `3` (daily ATRs to the stop) | gap continuation |
| `GAP_EXCLUDE`         | empty (never trade these)   | gap continuation |
| `NEWS_EXCLUDE`        | empty (never trade these)   | news sentiment, drift rule |
| `TTR_EXCLUDE`         | empty (never trade these)   | top trade rate |
| `GAP_UNIVERSE_SCANS`  | empty (scanner / `GAP_SYMBOLS`) | gap continuation |
| `GAP_UNIVERSE_TOP`    | `20` (names per scan)       | gap continuation |
| `GAP_NOTIONAL`        | `1500` ($ per position)     | gap continuation |
| `GAP_SHORTS`          | `1` (`0`: longs only)       | gap continuation |
| `GAP_EXIT_MOC`        | `1` (`0`: close at 15:55 instead of the closing auction) | gap continuation |
| `GAP_SKIP_LEVERAGED` | `1` (`0`: leveraged / inverse ETFs and ETNs allowed) | gap continuation |
| `GAP_SKIP_SSR_SHORTS` | `0` (`1`: no short under Rule 201) | gap continuation |
| `GAP_BE_ATR` | `0` (off; `a`: stop to all-cost break-even at +a ATR) | gap continuation |
| `GAP_BASKET_GIVEBACK` / `GAP_BASKET_ARM` | `0` (off) / `0.5` | gap continuation |
| `AGENT_EXCLUDE`       | empty (never trade these)   | agent desk, release reader |
| `AGENT_DAILY_USD`     | `1` ($ of Claude calls a day, all agents) | agent desk, release reader |
| `SEC_USER_AGENT`      | none (no news then): `Your Name you@example.com`, sent to www.sec.gov only | agent desk, release reader |
| `NEWS_SYMBOLS`        | `AAPL,MSFT,NVDA,AMZN,META,TSLA,GOOGL,AMD` | news sentiment |
| `NEWS_FINBERT`        | `0` (`1`: log FinBERT's score of every fresh headline, a record only; needs `requirements-news.txt`, about 1 GB and ~1 GB of memory) | news sentiment |
| `NEWS_REQUIRE_FINBERT` | `0` (`1`, the paper run: the quick rule buys only when FinBERT also scores the headline `NEWS_FINBERT_MIN` or higher; no model, no buys) | news sentiment |
| `NEWS_FINBERT_MIN`    | `0.5` | news sentiment |
| `NEWS_SECOND_LOOK`    | `0` (`1`, the paper run: what the word list calls good and FinBERT doesn't is put to Claude; paper accounts only; needs `requirements-agents.txt` and Claude access in the backend) | news sentiment |
| `NEWS_CLAUDE_USD`     | `0.25` ($ of Claude a day for that, all algos, apart from the agents'; read by the backend) | news sentiment |
| `NEWS_RULE`           | `quick` (bought 15 min after a headline naming the company, -3% stop, out 15:55; no edge) or `trail` (the rule before) | news sentiment |
| `NEWS_SESSIONS`       | `RTH,EXT,OVERNIGHT` (sessions it may enter in) | news sentiment |
| `SOXL_RULE`           | `after_fall` (`momentum`: the regime switch it replaced) | SOXL/SOXS |
| `SOXL_NIGHT_BARS`     | `0` (`1`: its regime also reads the night session's bars; lost more in a year's replay) | SOXL/SOXS |
| `DM_RISK_SYMBOLS`     | `SPY,EFA`                   | dual momentum |
| `DM_DEFENSIVE_SYMBOL` | `IEF`                       | dual momentum |
| `DM_CASH_PROXY`       | `BIL`                       | dual momentum |
| `DM_NOTIONAL`         | `2000`                      | dual momentum |
| `DM_LOOKBACKS`        | `42,126,252` (sessions; empty = 12-month return) | dual momentum |
| `DM_MARGIN`           | `0.01` (score edge to switch) | dual momentum |
| `RSI_SYMBOLS`         | `SPY,QQQ,IWM,XLK,EFA,EWA,EWC` | RSI pullback |
| `RSI_ENTRY`           | `10` (RSI2 below this buys) | RSI pullback  |
| `RSI_NOTIONAL`        | `2000` ($ per position)     | RSI pullback  |
| `RSI_MAX_HOLD_DAYS`   | `10` (sessions)             | RSI pullback  |
| `RSI_MAX_POSITIONS`   | `10` (held at once)         | RSI pullback  |
| `LCR_SYMBOLS`         | 25 large stocks             | low-close rebound |
| `LCR_PLACES`          | `5` (stocks bought after a signal) | low-close rebound |
| `LCR_NOTIONAL`        | `2000` ($ per stock)        | low-close rebound |
| `PAIR_SYMBOLS`        | `XLK:QQQ,EWA:EWC`           | pairs         |
| `PAIR_NOTIONAL`       | `1000` (per leg)            | pairs         |
| `PAIR_ETF`            | `1` (`0`: no new ETF pair; the dashboard's Start sets it) | pairs |
| `PAIR_RESIDUAL_MIN_VIX` | `20` (VIX's last close to open a stock side; `0` = any) | pairs |
| `OFI_RULE`            | `turn` (`book`: the old Level 2 scalper) | order flow    |
| `OFI_SYMBOLS`         | `SOXX` (`SPY` with `OFI_RULE=book`) | order flow    |
| `OFI_NOTIONAL`        | `5000`                      | order flow    |
| `OFI_RECORD_BOOKS`    | `0` (`1`: save every book `OFI_RULE=book` reads to `backtest/data/book_ofi/`; the dashboard's Start sets it) | order flow    |
| `OFI_MAX_BOOK_AGE`    | `10` (seconds: no entry on a book unchanged for longer) | order flow    |
| `TTR_NATIVE_EXITS`    | `1` (`0`: software ladder)  | top trade rate|
| `TTR_EXIT_LADDER`     | `1` (X5 exit ladder; `0`: the exits before it) | top trade rate|
| `TTR_SHORTS`          | `0` (`1`: sell signals open shorts) | top trade rate|
| `TTR_SHORT_BE_AT_COST`| `1` (`0`: shorts at +0.5×; only without the ladder) | top trade rate|
| `TTR_SKIP_SSR_SHORTS` | `1` (`0`: shorts on Rule 201 names too) | top trade rate|
| `TTR_ENTER_IMBALANCE` | `0.6`                       | top trade rate|
| `TTR_ENTER_LAST_MIN`  | `0.45`                      | top trade rate|
| `TTR_DEPTH_LINES`     | `3`                         | top trade rate|
| `TTR_SESSIONS`        | `RTH` (any of `RTH,EXT,OVERNIGHT`) | top trade rate|
| `TTR_RISK_PER_TRADE`  | `12` ($ lost at the stop)   | top trade rate|
| `TTR_MAX_NOTIONAL`    | `1500`                      | top trade rate|
| `TTR_DAILY_LOSS_LIMIT`| `-30` (live accounts only)  | top trade rate|
| `TTR_FLIP_EXIT`       | `0` (`1`: on)               | top trade rate|
| `TTR_FLIP_IMBALANCE`  | `0.5` (3-read mean against) | top trade rate|
| `TTR_FLIP_LAST_MIN`   | `0.35`                      | top trade rate|
| `TTR_FLIP_LINES`      | `2` (depth lines for held positions) | top trade rate|
| `TTR_FLIP_MIN_PROFIT` | `0` ($ kept after fees)     | top trade rate|
| `TTR_RECORD_BOOKS`    | `0` (`1`: save every book read to `backtest/data/book_ttr/`; the dashboard's Start sets it) | top trade rate|
| `TTR_MIN_PRICE`       | `2`                         | top trade rate|
| `TTR_RANK`            | `1` (`0`: plain rotation)   | top trade rate|
| `TTR_RANK_TOP`        | `6` (names that get depth)  | top trade rate|
| `TTR_SHADOW_RANK`     | `1` (`0`: no shadow ranking in `logs/top_trade_rate_shadow.csv`; it decides nothing) | top trade rate|
| `TTR_FRESH_LEAN_BELOW`| `0.25` (`0`: off)           | top trade rate|
| `OPT_SYMBOLS`         | `SPY,QQQ,IWM,GLD,TLT`       | option regime |
| `OPT_RISK_PER_TRADE`  | `300` (max loss per trade)  | option regime |
| `OPT_MAX_TOTAL_RISK`  | `1200` (summed max loss)    | option regime |
| `OPT_MAX_OPEN`        | `4`                         | option regime |
| `OPT_MAX_NEW_PER_DAY` | `2`                         | option regime |
| `OPT_MAX_CONTRACTS`   | `5` (units per trade)       | option regime |
| `OPT_DAILY_LOSS_LIMIT`| `300`                       | option regime |
| `OPT_EXIT_DTE`        | `10`                        | option regime |
| `OPT_STRATEGIES`      | `bull_call_spread` (also: the other verticals, iron condor, long options) | option regime |
| `QREC_FOLLOW_SECONDS` | `1` (how often the symbols a followed algo holds are saved) | quote recorder |
| `QREC_FOLLOW_MAX`     | `8` (held symbols at once: each takes a quote line) | quote recorder |
| `QREC_HELD_DIR`       | `backtest/data/quotes_held` (where they are saved) | quote recorder |
| `REC_SCANNER_DIR`     | `backtest/data/scanner` (the scanner's names, a file a day) | book recorder |
| `SREC_DIR`            | `backtest/data/scans`       | scan recorder |

Strategy parameters (thresholds, sizes, windows) are constants at the top of
each algo file, documented inline.

## Testing

Strategy behavior is covered by `backend/tests/algo_shared/test_algos.py`, which drives
the real cycle/monitor code against a mocked backend (`MockBroker` in
`conftest.py`) — entries, gates, ratchets, graduations, and exit accounting
all round-trip without IBKR:

The option-regime algo is tested end to end instead
(`backend/tests/strategies/test_option_regime.py`): the algo drives the real FastAPI
app in-process, whose real options routes and service run over a fake IB
that quotes options off Black-Scholes, fills (or rests) orders and keeps
positions.

```bash
pytest
```

## Discord notifier (`tools/discord_notifier.py`, dashboard card "Discord Notifier")

Places no orders. Posts to a private Discord server through incoming webhooks
read from the repo-root `.env` (git-ignored, never logged):

- `DISCORD_WEBHOOK_FILLS`: every new fill (time, algo, entry / exit, side,
  shares, symbol, price, order type when the backend still knows the order,
  fee, IB's realized P&L on a closing fill), batched per 5-s poll. Each execId
  is posted once (`logs/discord_notifier.state.json`); the first run marks the
  day's earlier fills as seen.
- `DISCORD_WEBHOOK_HIGHLIGHTS`: hourly (`DN_HIGHLIGHT_HOURS`, default 4,21 =
  04:00-20:59 ET) on trading days: health; today's closed trades and net per
  algo the scorecard's way (`scorecard.build` on the saved + live fills: by
  algo tag, `excluded.json` test fills left out, early-saved-day lots dropped);
  open positions with owner and stop status; fills this hour; what needs you.
- `DISCORD_WEBHOOK_ALERTS`: at once, then every `DN_REALERT_MINUTES` (30)
  while it lasts: backend / TWS / IB server down; data not live in a session;
  an owned position whose stops don't cover it exactly once where a stop is
  expected, for at least `DN_PROT_GRACE_SECONDS` (20: an algo's own exit cancels its
  stop seconds before the close fills); an algo that stopped; new error lines in an algo's run log (at
  most once per algo per `DN_REALERT_MINUTES`, and not while TWS is down: those are its 503s); a data
  recorder that should be recording but has gone quiet; the account's daily P&L (`/account/pnl`
  `dailyPnL`, the day's change in base currency: today's realized plus the open positions' move since the prior
  close) at or below -`DN_DAILY_LOSS_ALERT` (750; 0 = off) for `DN_DAILY_LOSS_GRACE_SECONDS` (30: IB's value dips
  for a moment at fills), which then stays open until the loss is back under 80% of that line; IB requests
  going unanswered (`/health` `ib_runtime`: abandoned + timed out + failed over the last hour at or above
  `DN_IB_REQUESTS_ALERT` (200; 0 = off) and a quarter of the requests sent, with the IB error codes that grew
  most; outside two incidents an hour had at most 169 (8% of those sent), the 12-10 night ~740 an hour with
  error 366, 12-12 midday up to 1,902). An alert that clears before its
  re-alert time drops the repeat it had queued (an algo's new error lines and a stopped algo excepted: those
  still post). Alert only: nothing is stopped.
- `DISCORD_WEBHOOK_CLAUDE`: never posted by the loop; `python
  backend/algo/tools/discord_notifier.py note "text"` posts one status note
  (the research loop's updates); it prints instead of logging, so it never opens a run log or
  touches the running notifier's pid marker.

Every message posted is also written to the notifier's run log (`posted to <channel>: ...`, the
first 5 lines), so an alert seen in Discord can be found afterwards.

Robustness: a failed post pauses that channel (10 s doubling to 5 min) and
nothing is lost meanwhile: unsent fills stay unsent, an alert stays pending, a
highlight stays due for the rest of its hour. A channel without a webhook is
skipped; the account number is never posted; mentions are disabled; messages
are chunked under Discord's 2000 characters and 429 answers wait `retry_after`.

## Private algos

Algos you don't want published live in `backend/algo/private/`, which is
git-ignored (it never reaches a commit or a clone). Put the scripts there plus
a `registry.json` with entries shaped like the ones in `algo_service.ALGOS`,
where `script` is a file inside that folder (`my_edge.py`, `algo/my_edge.py`):

```json
{"only": true,
 "algos": [{"key": "my_edge", "title": "My Edge", "script": "my_edge.py", "class": "MyEdgeAlgo",
            "stage": "paper", "style": "Intraday", "summary": "...", "sessions": ["RTH"],
            "symbols": ["XYZ"], "backtest": {"multi_day": false},
            "versions": [["2027-01-05", "first"]]}]}
```

They then appear on the dashboard like any algo (Start / Stop / Stop &
flatten, logs, ownership ledger, scorecard, allocator). The backend reads the
registry at start-up, so restart it after editing.

- **Which algos there are:** a plain list adds the entries to the shipped algos.
  An entry with a shipped algo's key takes its place: same order tag, ledger,
  positions and results. With `"only": true` the shipped algos that trade
  disappear everywhere (cards, scorecard, calendar, allocator, backtests) and
  only the recorders and other tools stay. Saved results under any other key are left out too.
- **Optional fields:** `symbols` (the stocks it trades: shown on the card, kept out
  of test orders, fetched by `reconcile --fetch`), `class` with `backtest`
  (`python -m backtest run my_edge` works; `multi_day`: it holds overnight),
  `expectation` (the fields of `reconcile.Expectation`), `run_env` and the
  other fields of a shipped entry.
- **Something wrong in the file:** an entry without a key or script, or a key listed twice,
  is left out; an unreadable file also hides the shipped algos, since one
  started under the same key would take over your positions. `scripts/preflight.py` fails on either.
- **The shipped algos again:** `PRIVATE_ALGOS=` (empty) in front of a command
  runs it without the private folder, e.g. `PRIVATE_ALGOS= python -m backtest run orb`;
  a path names another folder.

A script needs the shared helpers on its path: start it with

```python
import os, sys

sys.path.append(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)  # one more dirname in a subfolder
from utils import BackendClient, run_algo  # noqa: E402
```

(`append`, not `insert`: the checks then test a script against the public code they mean to. Give a
module another name than the public ones, which come first.)

### Their own repository

Make the folder a private git repository of its own; the public one never sees it. Keep in it the
strategy scripts (e.g. in `algo/`), their `tests/` and `registry.json`; anything that gives no edge away belongs in the
public `algo/utils/`.

- **Checks:** `scripts/private_check.sh` (also a step of `scripts/ci_check.sh`) lints them and runs
  their tests against the public code of the checkout it is run from, with the public test fixtures
  (logs and ledgers in a temporary folder), and prints both commits.
- **Versions:** `"versions": [["2027-01-05", "what changed"]]` in a registry entry, oldest first; the
  scorecard judges the current one only, as for public algos. The app leaves a malformed history out,
  so the local check fails on one (not a list of date and text, a date not `YYYY-MM-DD`, not oldest first).
- **A change to both:** a branch in each. Run `PRIVATE_ALGOS=<private branch folder>
  scripts/ci_check.sh` in the public branch's worktree. Merge the public one first, then the private one.
- **Deploying:** `./start.sh deploy` brings both repositories up to date, or neither: it first runs the
  private checks with the new code of both, in temporary worktrees.
