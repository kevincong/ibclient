# Full platform check

A check that every feature still works end to end: backend, dashboard, MCP server, against the
real IB session. Run it after a change that touches everything at once and that unit tests can't
fully vouch for:

- a major dependency upgrade (ib_async, FastAPI, mcp SDK, React / Vite, Python)
- a TWS / IB Gateway upgrade, or a new IBKR API version
- before a long unattended stretch (a holiday week), or when something feels off

It takes about an hour, most of it the browser part. Each run ends with a findings line at the
bottom of this file, and each finding becomes a PR or a backlog item. When a step caught
something, or missed something it should have caught, improve the step (or `scripts/smoke.py`)
in the same PR: the check gets better every time it runs.

**Paper only.** Before any step that places an order, `/health` must say `paper_trading` and the
account must start with `DU`. Test orders show up in TWS: say so before you send them.

## 1. Static (no IB): the change is sound

```bash
scripts/ci_check.sh --frontend   # CI's gates: ruff check + format, mypy, pytest + coverage, npm ci, lint, build
```

Pass: all green. A test that fails only on CI is timing-dependent: reproduce it by stretching the
timing (e.g. stagger the concurrent calls) before calling it a flake.

## 2. Every endpoint, read-only, and the backend log

```bash
.venv/bin/python scripts/smoke.py --log logs/backend.log --since HH:MM   # HH:MM = the restart
```

It calls every read route and the option previews against the live backend and checks the status,
the `{success, data}` envelope, non-empty data where data is expected, and broken numbers (NaN,
inf, a `Decimal(` string). It then compares what it called with `/openapi.json`: a new route that
is neither called nor listed in `NOT_CALLED` with its reason fails the run. A GET that fails and
passes on a second try is `FLKY`: reported, not failed. Several FLAKY lines on one data source
are worth a look.

Then the protections, harmless if one were missing (each POST cancels an order id that doesn't
exist, answered `cancelled: false`): a foreign `Host` is a 400 and a cross-site POST a 403 (the
request guard), a program's POST passes; an unknown `X-Request-Id` resent with `X-Request-Retry: 1`
is a 409 and a known one gets the first answer (resent POSTs never run twice); `/health` carries
`mode`, `accounts`, `server_version` (>= 228, TWS 10.53, for overnight `includeEarly`), `portfolio`
(synced) and `ib_runtime`. A probe can't tell a no-op cancel that ran twice from one that ran once:
the 409 is what shows the resend store is there.

Pass: exit 0. Session matters: outside RTH the scanners and top-trade-rate list are empty (allowed),
and no depth book streams after hours (then `peek` must answer 404).

The log summary groups the warnings and errors since `--since` and leaves out IB's routine codes
(farm status, missing market-data subscriptions, pacing notes). Read every group that's left:

- a Python traceback, a `Deprecat…` warning from a dependency
- an IB error that started with the change (e.g. 10148 "cannot cancel": a duplicate cancel)
- `reqHistoricalData: Timeout`: IB's history farm was slow; matters only if it persists

The trading agents, free and read-only (`--claude` adds one real run for under a cent):

```bash
.venv/bin/python scripts/agent_smoke.py
```

Pass: exit 0. Claude access that isn't set up is a SKIP.

## 3. Paper orders round trip (RTH)

```bash
.venv/bin/python scripts/smoke.py --orders T        # any $5-100 stock nobody trades
```

Refuses unless paper + DU, IB connected, live data, RTH, and the symbol isn't held or owned by /
pinned to an algo. Then: resting limit and GTC stop-limit (listed, tagged `e2e:smoke`,
cancelled), a 1-share marketable buy, a protective stop, and `POST /positions/close` (must cancel
the stop and sell). It always ends flat with no working order on the symbol, and adds its fills to
`excluded.json`. Cost: about $2 of commissions and the spread.

Then the algos' own restarts and closes, in a stock that is also held by hand:

```bash
.venv/bin/python scripts/algo_smoke.py VZ           # same refusals; 49 small orders, 30 fill; a stock not traded that day
```

Pass: `OK` and exit 0. Cost: about $24 of (paper) commissions.

Outside RTH, the venue check (also after IBKR changes its session routing, e.g. the 2026-12-06
cutover from its `OVERNIGHT` venue to SMART):

```bash
.venv/bin/python scripts/smoke.py --session-orders T   # in extended hours or overnight
```

One 1-share limit 10% under the bid, routed as the algos route the session, must be accepted
and is cancelled; it never fills (no cost). IB's messages on the order are printed. No stock
quotes 03:50-04:00 ET (between IBKR's overnight venue and pre-market): the guard refuses then.

## 4. Old version vs new, side by side (dependency upgrades only)

When a dependency changed behaviour (e.g. fewer option quotes after an upgrade), run the old
version next to the new one before blaming either:

```bash
git worktree add --detach /tmp/wt-old <commit before the upgrade>
python3 -m venv /tmp/venv-old && /tmp/venv-old/bin/pip install -r /tmp/wt-old/requirements.txt "<pkg>==<old>"
cd /tmp/wt-old && IB_CLIENT_ID=9 IB_CLIENT_ID_POOL=9 /tmp/venv-old/bin/uvicorn main:app --app-dir backend --port 8001
```

Pin the old version explicitly: a requirements line like `>=2.1` installs the new one. Ask both
ports the same thing in shuffled order, several rounds (IB's answers vary minute to minute), and
compare counts, not single answers. Stop the :8001 backend afterwards.

## 5. Dashboard in the browser (http://localhost:5173)

The automated part first (Playwright, in your installed Chrome; about 20 s):

```bash
cd frontend && npm run e2e                       # read-only
E2E_ORDERS=1 npm run e2e                         # + a far paper limit from the ticket, cancelled from its row (RTH, paper + DU)
npx playwright show-report e2e-report            # screenshots and traces of a failure
```

`frontend/e2e/dashboard.spec.js` fails on any console error, any backend answer >= 400 and, read-only,
any request that changes something (the option previews are allowed). One 404 is accepted: the order
book card's `peek` of a book that an earlier `/market/depth/active` answer on the page listed, i.e. a
book that ended between the two polls, as when the Book Recorder rotates (every 5 min) or top trade
rate moves its depth line (`e2e/ended.js`). It checks: the cards render
and the banner shows `/health`'s mode; every scan in the picker answers; symbol lookup moves the
chart, ticket and options panel; every chart interval loads bars; the option preview shows its legs
and risk (or says there are no two-sided quotes); the chain and positions tabs; an algo log opens,
filters and closes; the scorecard switches days; the backtest form opens and closes without running;
another backtest run opens. `DASHBOARD_URL` / `BACKEND_URL` point it elsewhere (e.g. :3000 / :8001).

The buttons themselves (what each sends, refusals, dead connections) are covered without orders by
`npm run e2e:mock`, against a simulated backend; CI runs it.

What it doesn't do, by hand: look at the charts and the payoff diagram; the marketable buy, Protect
and Close rows below (`smoke.py --orders` covers the same orders through the API); the order book
card while a book streams; TradingView. Then work down the list. "Look" = read it and compare with
the API; "act" = it sends something. A row that keeps passing by hand is a candidate for the spec.

| Area | Do | Pass |
|---|---|---|
| Page load | reload, read console errors and the network log | no console errors; no 4xx / 5xx in the resource list |
| Top bar | look | mode, TWS / IB server / live data match `/health`; session clock right |
| KPI strip | look | net liq, P&L, leverage, cushion plausible vs `/account/*` |
| Scan picker | step through every scan with the keyboard (it is a native select: scripted value changes don't reach React, and screenshots don't show the open list) | each one requests `/watchlist/scan/...` with the Scan Recorder's filters and gets a 200 (network log) |
| Symbol lookup | type a symbol, Enter | chart, ticket and options panel switch to it |
| Chart | 1m / 1h / 1D, TradingView toggle | bars render for each |
| Order ticket | **act (paper):** a 1-share limit far from the market | working-orders row: symbol, `manual:dashboard`, type, price, TIF, status; then cancel it from the row |
| Order ticket | **act (paper):** a 1-share marketable limit | fill appears in Fills with commission; position row appears |
| Protect card | **act (paper):** "Protect" on the new unprotected position, read the confirmation | stop placed; the row shows it as protected |
| Position close | **act (paper):** Close on that row, read the confirmation | it cancels the stop and sells; flat; no working order left (check `/orders/open`) |
| Quick Buy / Sell | don't click unless testing it: on paper it sends an order **without a dialog** (a market order in RTH, a marketable limit outside it) | (by design; live accounts get a confirmation); outside RTH the order is a LMT, `outsideRth`, at the touch + 0.5% |
| Options panel | Build & price the suggestion | legs, max profit / loss, breakevens, greeks, warnings, payoff diagram |
| Options chain | pick 2 legs, Price legs | a preview of exactly those legs (don't place) |
| Options positions | open the tab | lists option positions (or empty) |
| Order book card | open it while a book streams | ladder, spread, imbalance; no new depth line taken (`/market/depth/active`) |
| Algo cards | open a log (filters "Trades & risk" and "All"), look at owned / protection lines | log tails; protection status matches `/algos/` |
| Algo restart | after a deploy: `scripts/restart_algos.py --stale` (plan), then `--yes` (paper) | each algo back on current code, its owned symbols and stops re-adopted (one stop per position, `protection` ok) |
| Stop & flatten | only when an algo holds a paper position you want closed: Stop & flatten on its card | log ends `flatten finished; stopping`; if a close keeps failing, after 2 min `flatten error: still holding ...` then a `put back` line per symbol (its own stop, or the one still working for its remaining shares). Unit tests cover the failing close (`tests/algo_shared/test_restore_stops.py`) |
| Data recorders | look | last write recent; amber only when actually stale |
| Agent decisions card | switch days, click a reason (the card is there once the agent has decided something) | the cost matches the agent's `calls.jsonl`; the whole reason shows |
| Allocator card | look; flip a switch, then Undo | sizes match `/allocator/`; nothing is sent before Save |
| Performance calendar card | step through the months, click a day | the day's net equals the scorecard's total for that day |
| Scorecard card | switch days | totals change with the day and match `python -m backtest scorecard` |
| Backtests panel | open a run; open the New backtest form, then Escape (don't run) | charts render; the form lists the algos and the bar coverage |

Afterwards: `/orders/open` and `/positions/` hold nothing left from the test.

## 6. MCP tools (Claude app / Claude Code)

Restart the MCP server first (`/mcp`, or quit and reopen the Claude app): it runs the code it
started with. Then call, read-only: `get_status`, `get_quote`, `get_stock_price`, `get_positions`,
`get_portfolio`, `get_account_profile`, `get_open_orders`, `get_executions`, `get_pnl`,
`get_order_status` (an id from the fills), `get_top_trade_rate`, `list_watchlists`,
`analyze_option_regime`, `list_option_strategies`, `get_option_chain`, `get_option_quotes`,
`preview_option_strategy`, `preview_option_order`, `get_option_positions`.

Pass: each answers, numbers are plain floats, `get_status` shows its own client id (101-110) and
live data. Order tools only on paper and only if the change touched them.

## 7. Hygiene pass

What an upgrade leaves behind: local copies of a helper the codebase now has once (e.g. number
conversion), compatibility shims for the old version, version-conditional code, stale comments
and docs naming the old behaviour. `git grep` for the old API names; each removal is a small PR
with its test.

## 8. Record

Add a line below: date, why the check ran, what it found, and the PR or backlog item for each
finding. If a step should have caught something and didn't, change the step in the same PR.

## Findings log

| Date | Why | Found | Follow-up |
|---|---|---|---|
| 2026-12-02 | ib_async 2 → 3 | close re-cancelled a stop an algo had just cancelled (IB error 10148); local number helpers duplicating `ib_numbers`; Quick Buy sends a market order without a dialog on paper (by design); `/market/history` answers `success` with no bars when IB's history request times out | #287 (cancel + helpers); this file and `scripts/smoke.py`; history timeout: backlog |
| 2026-12-03 | first paper order runs after the ib_async 3 check (smoke `--orders`, e2e `E2E_ORDERS=1`) | backend sound: buy filled, the close cancelled the stop and sold, flat. Smoke read the position once right after the fill and missed it (IB reports it a moment later); the e2e order test looked for a "Buy T limit" button, but the ticket reads "Buy 1 T limit", so it had never placed an order | this PR: smoke polls the position after the fill as it already did after the close; the spec names the button as the ticket does. Both re-run on paper: 0 FAIL / passed |
| 2026-12-05 | Python 3.14 → 3.15 and a fresh venv on the latest releases (34 packages: fastapi 0.165.2, opentelemetry 1.46.1, pydantic 2.14.4, httpx2 2.18.0 ...) | all green outside RTH (Saturday): 1012 tests, ruff, mypy, frontend lint + build; smoke 53 checks 0 FAIL (43 of 61 routes), backend log clean; e2e 11 passed (orders skipped); every read-only MCP tool answered on client 101 with live data. Hygiene: `requirements.txt` still allowed fastapi 0.165.0 / 0.165.1 and the telemetry test kept a fallback for 0.165.1's logs entry point. Not run: paper orders (`--orders` needs RTH, `--session-orders` a session; none on a Saturday) and the by-hand browser rows | this PR: fastapi floor 0.165.2, fallback dropped. Paper orders: `--session-orders` Sun 12-06 evening (the OVERNIGHT → SMART cutover), `--orders` + `E2E_ORDERS=1` Mon 12-07 RTH |
| 2026-12-11 | the RTH paper-order part left open since the 12-05 upgrade | backend sound: smoke `--orders T` 77 checks, 0 FAIL (resting limit and GTC stop-limit listed and cancelled; the 1-share buy filled with its arrival quote, the close cancelled the stop and sold, flat); e2e `E2E_ORDERS=1` 11 of 12 passed, the ticket's far limit shown and cancelled. The failure was the test's: the order book card peeked PFE just after the Book Recorder's 5-minute turn on it ended (its book rows 14:36:12-14:41:11; the card's peeks answered 200, then 404), the 404 the card is built to show as "book gone" | this PR: the e2e accepts a peek 404 only for a book the page was told was streaming |
| 2026-12-13 | the robustness batch (#414-#442: request guard, resent POSTs, close lock, stops put back on a failed flatten, open orders unreadable vs empty, mode from the account) | all green on a Sunday (CLOSED): CI gates + frontend 7 of 7 (1276 tests); smoke 60 checks 0 FAIL (44 of 63 routes) incl. the new protections (Host 400, cross-site POST 403, unknown resend 409, known resend = first answer, `/health` blocks: paper, server_version 228, portfolio synced); backend log since the restart: only the warnings smoke itself causes; e2e 11 passed (order test skipped); 17 algos restarted on current code with their stops re-adopted. The smoke had no check of the guard or the resend store: added. A no-op probe can't show a POST ran once, only that the store answers (the 409). Not run: paper orders (no session on a Sunday), MCP tools (the MCP server still ran the old code) and the by-hand browser rows | this PR (smoke protections phase, docs); paper orders + Stop & flatten log check Mon 12-14 RTH |
| 2027-01-01 | the folder plan (#647-#653: tests, recorders, backtester, services and core in folders by subject) | moves only, no change in what runs: 3443 tests, 94.4% covered, 162 mock-dashboard tests, tick pipeline, agent smoke and the read-only dashboard run all pass. Left behind: a dozen comments and docs naming old paths, a README row for a rule top trade rate no longer runs, a few unused names. The weekly clock-ahead run had been red since 12-28: two tests read the real clock or shared a folder. Smoke on a holiday: the SPY iron condor preview is a 503 ("strike grid too coarse"). The 22 read-only MCP tools answer on the refactored code. Not run: paper orders (market closed) | this PR; iron condor again on Mon 01-04 in RTH, with `--orders` |
