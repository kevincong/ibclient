# Trading Algos — Operations Runbook

Standalone strategies that trade through the FastAPI backend. Each one runs as
its own process, but **none of them opens an IBKR connection** — they drive the
backend REST API over HTTP (default `http://localhost:8000`, override with
`BACKEND_URL`), so the backend keeps the single IB session and the algos never
compete with it (or each other) for market data.

```
top_trade_rate ─┐
soxl_soxs ──────┤            ┌──────────────┐        ┌─────────────┐
orb ────────────┼── HTTP ──> │ FastAPI      │── IB ──│ TWS/Gateway │
vwap_reversion ─┘            │ backend      │  API   └─────────────┘
                             │ (1 session)  │
                             └──────────────┘
```

Backend positions (`GET /positions/`) are every algo's source of truth for
what is held; on restart each algo adopts its existing positions and re-arms
protective stops rather than double-buying.

## Shared conventions

All four algos follow the same execution rules (mechanics in `algo_common.py`):

- **Marketable limits priced off the live bid/ask** (`/market/quote`): buys
  cross the ask, sells cross the bid, plus a small buffer. Never off a stale
  "last".
- **Spread gate**: no new entry when `spread/mid` exceeds the algo's
  `MAX_SPREAD_PCT` — the round-trip cost would eat the edge. Exits never gate.
- **Orders never rest**: an unfilled or partially filled limit is cancelled
  immediately, so it can't fill later as an orphan and grow the position.
- **Cancel-then-place for protective stops**: never two live SELL stops on one
  position (two could both fill and flip the book short).
- **Daily loss limits** halt new entries for the day; exits always run.
- **Per-run logs** are written to `backend/algo/logs/<name>_<timestamp>.log`.

## Running

The backend must be up first (`./start.sh start` or `fastapi dev backend/main.py`).

```bash
python backend/algo/top_trade_rate_algo.py
python backend/algo/soxl_soxs_momentum_algo.py
python backend/algo/opening_range_breakout_algo.py
python backend/algo/vwap_reversion_algo.py
```

## The algos

### `top_trade_rate_algo.py` — scanner momentum (RTH only)

Objective: protect mini profits across frequent trades. The risk design
follows the published "stocks in play" day-trading research (Zarattini,
Barbon & Aziz, SSRN 4729284 / 4824172): trade only unusually active names,
size stops off each symbol's own volatility (never fixed percentages), and
size positions off dollar risk (never fixed notional). Kaminski & Lo (JFM
2014) shows tight stops add value precisely in momentum regimes like these.

Polls IBKR's TOP_TRADE_RATE scanner every minute (its "stocks in play"
filter), quality-gates candidates (EMA stack aligned, above VWAP, bullish
RSI, positive ROC), scores them (activity + trend + momentum) and enters the
best first.

Per position, all brackets are multiples of a vol-scaled stop width
(1.5 × realized 30-min vol, clamped 0.8%–2.5%); shares = $12 risk / stop
distance, capped at $1,500 notional:

- **+0.5× stop — bank the mini profit**: sell half at the bid (realized) and
  ratchet the remainder's stop to breakeven. The trade as a whole can no
  longer lose.
- **+1.0× stop**: graduate the runner to a trailing stop, widened in
  stop-width tiers as it runs (clamped 0.5%–4%).
- Stalled positions (< 0.4× stop width after 45 min, not yet trailing) are
  time-stopped.
- Cooldowns are asymmetric: 30 min after a losing exit (regime likely
  turned), 10 min after a winner (trends that paid once often continue).

Flat by 15:55 ET.

### `soxl_soxs_momentum_algo.py` — leveraged pair regime switch (all sessions)

One momentum read on SOXL drives the pair: bullish → hold SOXL, bearish →
hold SOXS, neutral → flat; one side at a time, ~$1,000 notional. Hysteresis
(0.6% ROC to enter a regime, only 0.2% against to keep it), a 2-cycle signal
confirm, and a 10-minute minimum hold stop it from churning the spread on
noise. The −3% software stop is exempt from the hold and works in every
session. Outside RTH orders are session-configured limits (the overnight
session routes to the `OVERNIGHT` venue and needs overnight trading
permission).

### `opening_range_breakout_algo.py` — ORB (RTH, morning only)

Builds each symbol's 9:30–9:45 opening range (`ORB_SYMBOLS`, default
TSLA/NVDA/AMD/META/QQQ/SPY), then buys the first close above the range high
confirmed by volume (≥1.2× the range's average bar volume). Sizing is from
fixed dollar risk (default $15) with the stop at the range midpoint, capped
at $1,500 notional. Ladder: breakeven at +1R, trailing (one R wide) at +2R.
One attempt per symbol per day; entries end 11:30; flat by 15:55. Ranges
outside 0.15%–3% are skipped (too tight = noise stops, too wide = news risk).

### `vwap_reversion_algo.py` — index-ETF mean reversion (RTH, midday)

On `VWAP_SYMBOLS` (default SPY/QQQ): buys closes stretched ≥2σ below the
running session VWAP when a fast RSI(5) confirms the dip is washed out, ~$1,000
notional. Target VWAP−0.25σ, broker stop 2.5σ below entry, 60-minute time
stop, 20-minute cooldown per symbol. Entries 10:00–15:00 only (skips the
trendy open and close); flat by 15:55. A sigma floor skips sessions too quiet
to pay the round-trip cost.

## When to turn algos on and off

The algos gate themselves by session, so the simplest operation is to **leave
them running continuously**: outside their windows they idle, and daily state
(P&L limits, one-shots, cooldowns) resets on the next session.

If you start/stop them manually:

- **Turn on** before the session you care about — ideally a few minutes before
  9:30 ET. ORB and VWAP rebuild their session state from historical bars, so a
  late start mid-morning still works (ORB takes no entries after 11:30).
- **Turn off** after the 15:55 flatten completes and the log confirms flat
  (SOXL/SOXS is the exception — it may hold across sessions by design).
- **Do not kill an algo while it holds positions.** The broker-side stop
  survives, but the software management (breakeven/trailing ratchets, time
  stops, the 15:55 flatten) dies with the process — and protective stops are
  DAY orders, so an abandoned position goes into the close with an expiring
  stop. Flatten first (`POST /positions/close-all` or the frontend's exit-all).
- **Early-close days** (Jul 3, day after Thanksgiving, Christmas Eve): the
  market closes 13:00 ET, so the hardcoded 15:55 flatten never fires. Don't
  run the RTH algos those days, or flatten manually before ~12:55.
- Days with a scheduled open shock (CPI, FOMC) are reasonable manual skips
  for ORB — the opening range on those days is news, not structure.

## Environment variables

| Variable       | Default                     | Used by |
|----------------|-----------------------------|---------|
| `BACKEND_URL`  | `http://localhost:8000`     | all     |
| `ORB_SYMBOLS`  | `TSLA,NVDA,AMD,META,QQQ,SPY`| ORB     |
| `VWAP_SYMBOLS` | `SPY,QQQ`                   | VWAP    |

Strategy parameters (thresholds, sizes, windows) are constants at the top of
each algo file, documented inline.

## Testing

Strategy behavior is covered by `backend/tests/test_algos.py`, which drives
the real cycle/monitor code against a mocked backend (`MockBroker` in
`conftest.py`) — entries, gates, ratchets, graduations, and exit accounting
all round-trip without IBKR:

```bash
pytest
```

`analysis/` holds post-trade run reviews (log forensics that motivated the
current execution rules — start with `soxl_soxs_2026-06-26_review.md`).
