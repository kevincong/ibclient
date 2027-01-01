# Timeline and components

What this project is building: a trading platform on Interactive Brokers where strategies are
tested before they trade, every order is tagged and protected, and research results are kept
whether they are good or bad. Everything that trades does so on a paper account.

## Timeline

Dates are when the work first landed in the repository.

```mermaid
timeline
    title How the platform grew
    2025 : First order placement : Backend and dashboard (December)
    2026 spring : MCP server for Claude : Start and stop scripts
    2026 June-July : First two algos : Test suite
    2026 November : Options : Backtester : Data recorders : Discord alerts : CI and open source
    2026 December : Trading agents : Research team : Day loss limit and allocator : Company figures : Futures (read only) : News analysis
```

| When | What arrived |
|---|---|
| May to August 2025 | First scripts: placing orders, trailing stops |
| December 2025 | FastAPI backend and React dashboard: watchlists, positions, quick orders, P&L |
| March 2026 | MCP server, so the Claude app can read the account and trade |
| May 2026 | One script to start and stop everything; most-active list |
| June 2026 | First algos: top trade rate and SOXL / SOXS |
| July 2026 | Test suite that runs without a broker connection |
| October to early November 2026 | Hardened broker handling, bracket orders, algos started and stopped from the dashboard, trading from the phone |
| Mid to late November 2026 | Options, the backtester, research data recorders, S3 copy, Discord alerts, CI, public repository with a setup guide |
| Early December 2026 | Research process with rules fixed before looking, Python 3.15, better exits, backtests on recorded order books |
| 22 to 26 December 2026 | Trading agents (Claude decides, paper only), research team of agents, day loss limit, size allocator, company figures from SEC filings |
| 27 to 31 December 2026 | Futures market data and a shadow trend rule (no orders), news analysis shared by every algo, performance calendar, a pullback rule for top trade rate |
| 1 January 2027 | The code sorted into folders by subject: tests, recorders, backtester, services and core |

### What comes next

Planned, not promised.

- **News service:** one stream of news from every source, tagged by kind, which the algos and the
  dashboard read; then a record of how the price moved after every story, traded or not.
- **Smaller accounts:** which algos and sizes would make sense with a few thousand dollars.
- **Futures orders:** only if a futures rule first passes its test. There is no futures order code today.

## Major components

| Component | What it does | Where |
|---|---|---|
| **Backend API** | The one broker session: orders, positions, market data, options, news, limits | `backend/app/`, `backend/main.py` ([API](api.md)) |
| **Dashboard** | The trading desk in a browser: order ticket, positions, algos, backtests, calendar | [`frontend/`](../frontend/README.md) |
| **Algos** | Strategies as separate processes, each managing only what it opened | [`backend/algo/`](../backend/algo/README.md) |
| **Trading agents** | Claude reads filings and results and decides, within limits code checks (in development) | [`backend/agents/`](../backend/agents/README.md) |
| **Backtester** | Runs the same algo code on a simulated broker and clock | [`backend/backtest/`](../backend/backtest/README.md) |
| **Data recorders** | Save what the broker can't give back: ticks, order books, scanner lists, quotes | `backend/algo/tools/` ([data](data.md)) |
| **Safety** | Protective stops at the broker, day loss limit, allocator, paper-only agents, kill switches | `backend/app/core/` |
| **Research** | Registered tests, judges and the research team's roles | `research/` |
| **MCP server** | Lets Claude read the account and place orders you confirm | [MCP server](mcp-server.md) |
| **Alerts and operations** | Discord messages, preflight check, deploy, backup and restore | `scripts/` ([runbook](runbook.md)) |

How they connect is drawn in the [README](../README.md#what-it-is).
