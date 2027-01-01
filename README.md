<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/banner-dark.png">
  <img src="docs/images/banner-light.png" width="100%" alt="ibclient: an open-source algo trading desk for Interactive Brokers">
</picture>

# Algo trading platform for Interactive Brokers

ibclient is open-source software in Python for algorithmic trading with an Interactive Brokers (IBKR) account: a
trading desk in the browser, fourteen algos (trading bots you start and stop one by one), a backtester that runs the
same algo code on simulated time, and an [MCP server](docs/mcp-server.md) that lets Claude see your account and trade
it. In development: an AI agent that reads company news and places its own paper orders.
**Every algo carries the verdict of its own tests, and so far none has a proven edge.**

[![CI](https://github.com/kevincong/ibclient/actions/workflows/ci.yml/badge.svg)](https://github.com/kevincong/ibclient/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
![Python 3.15](https://img.shields.io/badge/python-3.15-3776AB?logo=python&logoColor=white)
![Node 22 | 24 | 26](https://img.shields.io/badge/node-22%20%7C%2024%20%7C%2026-339933?logo=node.js&logoColor=white)
![React 19](https://img.shields.io/badge/react-19-61DAFB?logo=react&logoColor=black)
![IBKR](https://img.shields.io/badge/broker-Interactive%20Brokers-D81222)

[Quick start](#quick-start) ·
[Setup guide](docs/setup.md) ·
[Algos](#the-algos) ·
[Agents](#trading-agents) ·
[Claude (MCP)](docs/mcp-server.md) ·
[Runbook](docs/runbook.md) ·
[Timeline](docs/timeline.md) ·
[Data and backup](docs/data.md) ·
[API](docs/api.md) ·
[Backtester](backend/backtest/README.md) ·
[Dashboard](frontend/README.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-dark.png">
  <img src="docs/images/dashboard-light.png" width="100%" alt="The dashboard: account figures, a watchlist with the algos' positions, a live chart and the order ticket">
</picture>

<sub>The real dashboard on a made-up day. No price, position or result in these pictures is real.</sub>

</div>

> [!WARNING]
> **Research software, provided as is, with no warranty. Not financial advice.** Trading can
> lose more than you put in. The bundled algos are experiments and none of them has a proven
> edge: their own verdicts, below, say so. **Run everything on an IBKR *paper* account first,
> for weeks.** Moving to live trading is your decision and nothing here does it for you.

## A look around

<table>
<tr>
<td width="50%" valign="top">

**Positions**, who holds each, and whether it has its stop

<img src="docs/images/positions.png" alt="Six positions with the algo that holds each, profit, and the stop or trail that protects it, above the working orders">

</td>
<td width="50%" valign="top">

**Options** as one order, with the most you can lose

<img src="docs/images/options.png" alt="A bull call spread with its legs, payoff diagram, maximum profit and loss, breakeven and chance of profit">

</td>
</tr>
<tr>
<td width="50%" valign="top">

**Backtest** the algos' own code, and see every trade

<img src="docs/images/backtest.png" alt="A backtest: net result after fees, trades, win rate, drawdown and the curve of cumulative profit">

</td>
<td width="50%" valign="top">

**Algos** you can start, stop or flatten one by one

<img src="docs/images/algos.png" alt="Algo cards with state, orders, fills, exits, the last log line and buttons to stop or flatten">

</td>
</tr>
</table>

## What it is

```mermaid
flowchart LR
    UI["React dashboard<br/>:5173"] -- HTTP --> API
    ALGOS["Trading algos<br/>separate processes"] -- HTTP --> API
    AGENTS["Trading agents<br/>in development, paper only"] -- HTTP --> API
    AGENTS <--> CLAUDE["Claude API"]
    API["FastAPI backend :8000<br/>holds the ONE IBKR session<br/>risk state, order tags, stops"] -- ib_async --> TWS["TWS / IB Gateway<br/>7497 paper · 7496 live"]
    MCP["MCP server<br/>Claude app / Claude Code"] -- "own session<br/>client id 101-110" --> TWS
    ALGOS -.-> BT["Backtester<br/>same algo code,<br/>simulated backend and time"]
```

The design rule: **only the backend talks to IBKR**. The dashboard and the algos are HTTP
clients, which avoids TWS session conflicts and keeps risk state in one place. An algo only
manages the positions it opened (every order carries an `orderRef` tag and a per-algo
ownership ledger), so a position you place by hand is never touched by an algo.

## Highlights

| | |
|---|---|
| **Orders** | Market, limit, stop / stop-limit, trailing, **bracket** (IB adjustable stops, OCA), quick orders, safe closes (resting exits cancelled first, whole shares), kill switches |
| **Market data** | Live quotes with a delayed / frozen flag, history (incl. adjusted and BID/ASK bars), **Level 2 depth**, order flow (Lee-Ready), relative volume, news, any of IB's 242 scanners |
| **Options** | Chains and greeks, a trend × volatility **regime classifier** that recommends a strategy, previews with max loss / breakevens / probability of profit, one-order combo placement, closes and rolls, a guard against uncovered short calls |
| **Algos** | Fourteen strategies with ownership ledgers, protective stops at the broker, data-feed guards, per-algo start / stop / flatten |
| **Risk** | A day loss limit for the whole account (warns on paper, refuses new risk on a live one) and an allocator that can size each algo by the market's state or by its risk (both off until you switch them on) |
| **Company data** | What each company had reported to the SEC by a given day, FINRA short interest, earnings dates; futures contracts and prices (read only) |
| **News** | Headlines and articles from your IBKR news subscriptions, with sentiment scoring (FinBERT, and on paper accounts an optional second look by Claude) shared by the algos |
| **Agents** | In development: Claude reads a piece of news, decides whether to trade it and places its own orders, within limits that code checks. Locked to paper accounts by the backend |
| **Research data** | Recorders that place no orders save what IB cannot give back (every tick of SPY and QQQ, Level 2 books, scanner lists, fills); finished days become verified Parquet and the lot is copied to a private S3 bucket by an upload-only user |
| **Backtester** | Runs the **unmodified algos** against a simulated backend on simulated time (about a second per trading day), with real spreads, a modelled order book, IBKR commissions and a paper scorecard |
| **Dashboard** | KPIs, scanner, chart, risk-sized order ticket, options panel with payoff diagram, positions with stop coverage, algo monitor with live logs, a performance calendar (today live), allocator, backtest and scorecard panels |
| **Claude** | [MCP server](docs/mcp-server.md) with orders, options, `get_status`; drive a session from your phone with Remote Control; an optional hourly research loop |
| **Discord** | Fills, an hourly summary and alerts (disconnects, missing stops, errors) on your phone |
| **Tests** | A large pytest suite that runs **without IBKR** (mocked backend, in-process ASGI) and covers whole trading days and the agents' whole workflow, plus CI on every PR; smoke tests for the real backend and paper TWS |

## The algos

Honesty first: these exist to test ideas and the platform, not to make money. Each one
carries a lifecycle stage and a one-line verdict from its own backtests, shown on its
dashboard card. None has passed the bar for more than paper trading.

| Algo | Style | Horizon | Verdict from its own tests |
|---|---|---|---|
| `top_trade_rate` | Momentum pullback | Intraday | On paper since 31 December 2026 without a backtest; the order book rule it replaced lost |
| `orb` | Opening-range breakout | Intraday | Kept on paper to compare real fills with the simulator; lost in every backtest period |
| `vwap_reversion` | VWAP breakout | Intraday | Beat the rule it replaced on unseen days, but only about breaks even after costs |
| `gap_continuation` | Momentum | Intraday | Buying gap-ups lost in every test; selling gap-downs short broke even over 2022-26 |
| `order_flow_imbalance` | Momentum | Intraday | With a large day that turns against yesterday; replaced an order book scalper that lost on fees. Small gain in the backtest on 2023-26, its last year lost |
| `news_sentiment` | Event-driven | Multi-day | Buys good results and holds three days; lost over a year it had not seen. On paper to improve |
| `soxl_soxs` | Mean reversion | Overnight | SOXL the morning after a falling day: each year of 2019-24 positive on days not looked at before, lost in autumn 2026 |
| `etf_dual_momentum` | Trend following | Multi-month | +79% vs +186% for holding SPY (2017-26 replay) |
| `rsi_pullback` | Mean reversion | Multi-day | A small gain over the market's drift in 17 years of daily prices, not proven |
| `low_close_rebound` | Mean reversion | Overnight | Made money in each year of 2022-26, on days not looked at before; mostly a bet on the market's rebound |
| `month_end_treasury` | Calendar | 3 days a month | +0.13% a month after fees on 2019-26 daily closes; its test on a sister ETF narrowly missed significance |
| `pairs_stat_arb` | Market neutral | Multi-day | Stock pairs gained a little on 2017-26 prices once they opened only after a VIX of 20, not proven; ETF pairs made about nothing and are off |
| `agent_releases` | Claude reads results | Overnight | Untested: every call is scored from its first day on |
| `option_regime` | Defined-risk options | Multi-week | Loses after costs on modelled option prices, 2009-26; no edge found |

A fifteenth, `futures_trend`, only logs what a futures trend rule would hold: it failed its test and places no orders.

Plus six non-trading tools (Book, Quote, Scan and Tick recorders for research data, a memory
recorder for this machine, and the Discord notifier). Strategy details, risk rules and when to turn each on or off:
[backend/algo/README.md](backend/algo/README.md). You can add your own without publishing
them: see [Private algos](backend/algo/README.md#private-algos).

## Trading agents

**In development: there is no evidence that one makes money.** An agent is an
algo whose decisions Claude makes. One, the Release Reader (`agent_releases` above), reads results releases and
trades its call overnight. The other, the trading desk, reads the filings companies send to the SEC, decides whether to trade
one, and looks after the position for up to ten trading days.

- **It places its own orders, on paper accounts only.** The backend refuses an agent's order on a live
  account. No setting lifts that.
- **Code keeps the limits.** Size, risk, trading hours and the stop are checked for every order. The model
  can only be told no, and why.
- **The news can't redirect it.** The order is always in the stock the news is about, once.
- **Costs are capped** per day, and every decision is kept with its whole conversation.

The workflow is tested end to end without a network or a paid call. How it works, its limits and how to
test it: [backend/agents/README.md](backend/agents/README.md).

## Research data and backup

The platform saves what IBKR cannot give back, then keeps it safe off the machine. Recorders
(they place no orders) write one folder per day; finished days are checked and compressed; an
upload-only user copies everything worth keeping to a private S3 bucket.

```mermaid
flowchart LR
    IB["IBKR<br/>TWS / Gateway"] --> API["FastAPI backend"]
    API -- "REST: quotes, books,<br/>scans, tick streams" --> REC["Recorders<br/>tick, book, quote, scan<br/>(place no orders)"]
    REC --> LOCAL["backend/backtest/data<br/>CSV, one folder per day"]
    LOCAL -- "after midnight New York<br/>tick_close.sh" --> PQ["finished tick days<br/>verified Parquet"]
    PQ --> SYNC["data --sync<br/>upload only, never deletes"]
    LOCAL -- "after the close<br/>after_close.sh" --> SYNC
    SYNC --> S3[("S3 bucket<br/>private, encrypted, versioned")]
    LOCAL --> RES["Backtester and research<br/>Python, pandas, DuckDB"]
    S3 -.-> RES
```

- **Tick Recorder.** Every quote change and every print of SPY and QQQ (IB allows two symbols of
  tick-by-tick data; its historical ticks cannot backfill a day, so only live recording works).
- **Four tiers** (`python -m backtest data`): recordings (backed up daily), sensitive recordings
  such as fills (backed up under their own prefix), market data and results (backed up as one
  archive per set), and process state (never).
- **Parquet, lossless.** A finished tick day is converted in chunks and re-read against the CSV
  value for value before the CSV is removed; anything that does not match is gzipped instead.
  A simulated day of 3.5 million ticks went from 137.5 MB to 16.8 MB.
- **Closed by date, not by trading hours**, so the same rule holds however long US
  trading hours get.
- **Upload-only credentials.** The IAM user can put and list on four prefixes: no read, no delete.

Layout, restore commands, reading the files in pandas or DuckDB and the bucket setup:
[docs/data.md](docs/data.md).

## Quick start

You need an IBKR **paper** account with TWS (or IB Gateway) running and the API enabled; the
[setup guide](docs/setup.md) walks through the account, data subscriptions and every TWS
setting. Then:

```bash
git clone https://github.com/kevincong/ibclient.git && cd ibclient
python3.15 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
(cd frontend && npm install)

./start.sh start                # backend :8000 + dashboard :5173 (logs in logs/)
curl -s localhost:8000/health   # expect "status":"healthy", "mode":"paper_trading", a DU… account
```

Open <http://localhost:5173>, size a small bracket order on a liquid symbol during regular
hours, and watch it fill. Interactive API docs are at <http://localhost:8000/docs>.

## Safety by design

- **Paper by default.** `backend/config.json` ships on the paper port; every runbook command
  starts by checking `/health` reports `paper_trading` and a `DU…` account.
- **Stops live at the broker.** The entry algos use IB brackets, so the protective stop exists
  the instant the entry fills; the dashboard flags any position without one.
- **Algos pause when data isn't live** (for example when the IBKR mobile app is logged in on
  the same username) and never act on delayed prices.
- **Ownership.** Algo orders are tagged `algo:<name>`, manual ones `manual:*`; cancel and close
  only touch what the caller owns.
- **Kill switches.** Cancel-all and flatten-all on the dashboard and as API calls.
- **Day loss limit.** Past 3% of the day's starting value, a live account refuses orders that add risk until the next
  trading day; a paper account only warns unless you ask it to block.
- **No credentials.** You log in to TWS yourself; the project never sees your password.

## Questions and answers

**Can Claude trade my Interactive Brokers account?** Yes, through the [MCP server](docs/mcp-server.md). It reads your
positions and prices and places orders, and it is told to ask you first. Start with a paper account.

**Do the trading bots make money?** None has a proven edge. [The table above](#the-algos) says how each one did.

**Can I backtest my own strategy?** Yes. Write it once, as an algo: the [backtester](backend/backtest/README.md) runs
that same code on past days, with spreads and IBKR's commissions.

**What can it trade?** US stocks and ETFs, and options on them. Futures can be looked at, not traded. No forex, crypto or
index options.

**Does it work with IB Gateway?** Yes, with TWS or IB Gateway, 10.51 or newer
([settings](docs/setup.md#3-tws--ib-gateway-settings)).

## Documentation

| | |
|---|---|
| [docs/setup.md](docs/setup.md) | Full setup: IBKR account, market data, TWS settings, install, first order, Discord, Claude, Docker, troubleshooting |
| [docs/runbook.md](docs/runbook.md) | Day-to-day commands: checks, start / stop, deploy, after the close, backtests, working from a second machine |
| [docs/data.md](docs/data.md) | Research data: what is recorded, the four tiers, tick days as Parquet, the S3 backup, restore and bucket setup |
| [docs/api.md](docs/api.md) | The REST API |
| [docs/timeline.md](docs/timeline.md) | What the project is building: its timeline and major components |
| [docs/mcp-server.md](docs/mcp-server.md) | The MCP server: Claude reads and trades an IBKR account. Set-up, tools, what protects you |
| [backend/algo/README.md](backend/algo/README.md) | Every algo: rules, risk, operations, private algos |
| [backend/agents/README.md](backend/agents/README.md) | The trading agents: workflow, limits, records, testing (in development) |
| [backend/backtest/README.md](backend/backtest/README.md) | The backtester, its data and what it models |
| [frontend/README.md](frontend/README.md) | The dashboard |
| [CLAUDE.md](CLAUDE.md) | Architecture notes and conventions for working on the code (also read by Claude Code) |
| [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [Code of conduct](CODE_OF_CONDUCT.md) | How to contribute, how to report a vulnerability, community rules |

The same pages are mirrored to the repository's **Wiki** tab on every push to `main`
(`scripts/sync_wiki.py`); edit the files in the repo, not the wiki.

## Repository layout

```
backend/
  app/                FastAPI app: api/ (thin routes), models/ (request models), and by subject
                      core/ (ib, orders, market, company) and services/ (orders, market,
                      company, algos)
  algo/               the trading algos (HTTP clients)
    utils/            what they share: backend client, ownership ledger, runtime, indicators
    tools/            programs that never trade: the recorders and the Discord notifier
    private/          git-ignored, for your own algos
  agents/             trading agents that run on Claude (in development, paper only)
  backtest/           the backtester: sim/ (simulated backend, clock, broker), sources/ (data from
                      outside), recordings/, daily/ (daily-close strategies), performance/ (scorecard)
  tests/              pytest suite (no IBKR needed), in folders by subject
  main.py             API entry point          mcp_server.py   MCP server for Claude
  config.json         IBKR connection settings
research/             registered tests, their judges and the research team's roles
frontend/             React 19 + Vite + Tailwind dashboard
docs/                 timeline, setup guide, runbook, data and backup, API and MCP reference
scripts/              pre-open check, after-close data routine, tick-day close + S3 copy, backup verify / restore / bootstrap, disk and log tools (scripts/README.md)
start.sh              start | stop | restart | resume | deploy | remote
Dockerfile            the backend API only (see docs/setup.md)
```

## Development

```bash
pip install -r requirements-dev.txt
pytest                              # no IBKR needed
scripts/ci_check.sh --frontend      # everything CI checks: lint, types, tests with coverage, the dashboard
```

New algo code must read time through `utils.now_ny()` / `clock.monotonic()` and sleep through
`asyncio.sleep`, never `time.time()` or `datetime.now()`, so it backtests unchanged. Read
[CLAUDE.md](CLAUDE.md) for the conventions before changing order or risk code.

## Going live

Nothing here flips to live trading by itself. Going live means changing `IB_MODE` and the port
yourself and logging TWS in to a live account. Before you do: run each algo you intend to use
on paper for a long stretch, compare its real fills and fees with its backtest expectation
(the dashboard scorecard does this), start with the smallest size, and keep the kill switches
in reach. You are responsible for what runs on your account.

The trading agents stay on paper even then: each one has to be cleared for live in the code
([how](backend/agents/README.md#paper-and-live)).

## Support

If this saved you time, you can [sponsor on GitHub](https://github.com/sponsors/kevincong) or
[buy me a coffee on Ko-fi](https://ko-fi.com/kevincong). It is a thank-you,
not a purchase: support isn't promised and nothing here is a trading service.

## License

[MIT](LICENSE). The software is provided "as is", without warranty of any kind. Nothing here
is investment advice.

Not affiliated with or endorsed by Interactive Brokers.
