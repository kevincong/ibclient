# Setup guide

Everything you need to go from nothing to a working paper-trading desk: the IBKR
account and data subscriptions, the TWS settings, the install, the first order,
the algos, Discord notifications, Claude integration, Docker and troubleshooting.
Back to the [README](../README.md).

**On this page:** [IBKR account](#1-ibkr-a-paper-account) ·
[Market data](#2-ibkr-market-data-subscriptions) · [TWS settings](#3-tws--ib-gateway-settings) ·
[Install](#4-install-the-project) · [Configure](#5-configure) · [First run](#6-start-it-and-check-it) ·
[First order](#7-first-paper-order) · [Algos](#8-trading-algos-optional) ·
[Discord](#discord-notifications-optional) · [Claude](#claude-phone-and-the-research-loop-optional) ·
[Docker](#docker) · [Configuration](#configuration) · [Troubleshooting](#troubleshooting)


Plan on about an hour the first time, most of it IBKR account steps. Steps 1-2
are outside this repo; the project itself only needs a running TWS or Gateway.

## What you need

| Need | Notes |
|---|---|
| An IBKR account | A funded account is **not** required for paper trading, but IBKR opens the paper account from a live-account application, which takes a few days to approve |
| TWS (Trader Workstation) or IB Gateway 10.51+ | Download from IBKR, stable or latest. Gateway is lighter; TWS has windows you can watch. Older builds can't speak the protocol `ib_async` 3 uses (Help → About shows the build) |
| Python 3.15 | The project's version (CI and the Docker image use it too); the code uses 3.14+ syntax, older interpreters can't import it |
| Node.js 22.12+ | Dashboard only (Vite 8); CI builds it on 22, 24 and 26 |
| macOS or Linux | Developed on macOS; `start.sh` is a shell script. On Windows use WSL |
| A US-equity data subscription | Without real-time data, quotes come back delayed and the algos refuse to enter (see step 2) |

## 1. IBKR: a paper account

1. Open an account at [interactivebrokers.com](https://www.interactivebrokers.com)
   (the paper account is created from it).
2. In Client Portal go to **Settings → Account Settings → Paper Trading Account**
   and create it. IBKR gives it its own username (often a `DU…` account number).
   Log in to TWS with *that* username (or, in recent TWS versions, with your
   live username and the **Paper Trading** toggle on the login window).
3. Note the account number shown in TWS's title bar: paper accounts start with
   `DU`. Every safety check in this project's runbook relies on that.

## 2. IBKR: market data subscriptions

Paper accounts have no market data of their own: they borrow your live
account's subscriptions. In Client Portal open **Settings → Account Settings →
Paper Trading Account** and enable *Share real-time market data subscriptions
with paper trading account*, then subscribe on the live account under
**Settings → Market Data Subscriptions**. IBKR renames and re-bundles these
now and then, so match by function; most are a few dollars a month and some
are waived by commissions:

| You want | Subscribe to something like | Without it |
|---|---|---|
| Real-time US stock quotes, bars, scanners (needed by every stock algo) | A US equity bundle, e.g. *US Securities Snapshot and Futures Value Bundle* plus the NYSE / NASDAQ / AMEX Level 1 packages | Quotes are delayed or frozen; algos pause entries |
| Level 2 depth (top trade rate, order flow imbalance, Book Recorder) | *NASDAQ TotalView* and / or *NYSE ArcaBook* | `/market/depth` is empty; those algos can't trade |
| US options quotes and greeks (option regime algo, options panel) | *OPRA (US Options Exchanges)* | Only delayed option quotes; the algo won't trade |
| News headlines | A news provider, e.g. *Dow Jones* | `/news/*` is empty; the news algo has nothing to read |

IBKR allows **100 simultaneous streaming market-data lines** and **3
simultaneous Level 2 books** per account. The backend budgets lines
(`IB_MAX_MKT_LINES`, `IB_MAX_DEPTH_LINES` below) so its algos stay inside them,
but TWS watchlists and the IBKR mobile app on the same username count too.

> **One login at a time.** IBKR streams market data to one session per
> username. If the IBKR mobile app (or Client Portal) is signed in on the same
> username as TWS, TWS silently falls back to delayed data and history and
> scanner requests fail. The dashboard shows a red banner when that happens.
> Use the app's *Log Out* (closing it isn't enough), or give the phone its own
> username (Client Portal → Settings → Users & Access Rights).

## 3. TWS / IB Gateway settings

Log in to **paper** TWS, then open **File → Global Configuration** (Gateway:
**Configure → Settings**) and set:

| Where | Setting | Value | Why |
|---|---|---|---|
| API → Settings | Enable ActiveX and Socket Clients | **on** | Lets this project connect at all |
| API → Settings | Read-Only API | **off** | If on, every order is rejected |
| API → Settings | Socket port | **7497** (TWS paper) | Must equal `port` in `backend/config.json`. Defaults: TWS 7497 paper / 7496 live; Gateway 4002 paper / 4001 live |
| API → Settings | Allow connections from localhost only | **on** | Nothing outside this machine can reach the API |
| API → Settings | Trusted IPs | `127.0.0.1` | Prevents a confirmation popup on every connect |
| API → Settings | Master API client ID | leave **empty** | Each process uses its own client id (see below) |
| API → Precautions | Bypass Order Precautions for API Orders | **on** (paper) | Otherwise TWS can stop on a popup (e.g. size limit warning) and the API order just waits |
| Lock and Exit | Auto restart (not auto log off) | **on**, pick a time | TWS restarts itself nightly and logs back in without you; the backend reconnects on its own |

Keep TWS (or Gateway) logged in and running whenever you use the project.
Each process gets its own *client id*: the backend uses `client_id` from
`config.json` (1), MCP servers take the first free id of 101-110. If you see
"client id already in use" (TWS error 326), see Troubleshooting.

## 4. Install the project

```bash
git clone https://github.com/kevincong/ibclient.git
cd ibclient
python3.15 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt      # runtime
pip install -r requirements-dev.txt  # + test / lint tools (optional)
cd frontend && npm install && cd ..
```

`start.sh` and the MCP config both expect the virtualenv at `.venv/` in the
repo root, so create it there.

## 5. Configure

`backend/config.json` ships set to paper trading (TWS port 7497). Change
`port` there if you use IB Gateway (4002) or a different socket port.

Optional overrides go in a `.env` file (git-ignored; start from
`cp .env.example .env`). You do **not** need `.env` for a first run. The
settings you may want:

| Variable | Meaning |
|---|---|
| `IB_MODE` | `paper_trading` (default) or `live_trading`: which `config.json` section to use (`/health` `mode` comes from the accounts TWS is logged in to, `DU...` = paper; a mismatch is warned in `logs/backend.log`) |
| `IB_HOST`, `IB_PORT`, `IB_CLIENT_ID` | Override the selected section |
| `IB_MAX_MKT_LINES` | Streaming quote lines this process may hold (backend 50, MCP server 10; IBKR's total is 100) |
| `IB_MAX_DEPTH_LINES` | Level 2 books this process may hold (IBKR's total is 3) |
| `DISCORD_WEBHOOK_*` | Discord notifier channels, see [below](#discord-notifications-optional) |

IBKR login credentials are **never** read or stored by this project: you log
in to TWS yourself. Don't put passwords in `.env`.

## 6. Start it and check it

With TWS logged in to your paper account:

```bash
./start.sh start        # backend on :8000, dashboard on :5173; output in logs/
curl -s localhost:8000/health
```

A healthy answer contains `"status":"healthy"`, `"ib_connected":true`,
`"mode":"paper_trading"`, an account starting with `DU`, and (during market
hours) `"market_data":{"live":true,...}`. If not, jump to
[Troubleshooting](#troubleshooting). Open **http://localhost:5173**; the top bar
shows mode, TWS and live-data status and the session clock. Interactive API
docs are at `http://localhost:8000/docs`. `./start.sh stop` / `restart` /
`logs` do what they say; `stop` stops the algos too and `./start.sh resume` starts
them again (`start` and `restart` never start algos, and say when a `stop` left some down). (Without `start.sh`: `fastapi dev backend/main.py`, which reloads on any `.py` change in the project,
and `cd frontend && npm run dev`.)

## 7. First paper order

In the dashboard pick a liquid symbol (e.g. SPY), size a small bracket order in
the order ticket and send it during regular hours (09:30-16:00 New York). Watch
it appear under working orders, then fill, then close it from the positions
table. This proves the whole path: dashboard → backend → TWS → exchange.

## 8. Trading algos (optional)

Start them from the dashboard's algo cards (**Start / Stop / Stop &
flatten**) or `POST /algos/{key}/start`. The dashboard sets each algo's own
symbols so no two algos trade the same name; a script run by hand
(`python backend/algo/<name>_algo.py`) uses its own defaults, which overlap.
Start with one, watch it for a few sessions, and read its section in
[backend/algo/README.md](../backend/algo/README.md) first: it lists what it
trades, its risk rules and when to turn it off. Every algo prices off the live
quote, skips wide spreads, and pauses when data isn't live.

## Discord notifications (optional)

The Discord notifier posts to your phone: every fill, an hourly summary
(04:00-20:00 New York on trading days: health, P&L per algo, positions and
whether each has a stop) and immediate alerts (TWS disconnected, data lost,
missing or doubled stop, an algo died, new errors in a log, the account's daily P&L
below -750 for 30 s, `DN_DAILY_LOSS_ALERT`, IB requests going unanswered, 200+ an hour,
`DN_IB_REQUESTS_ALERT`). It places no
orders. A restart or redeploy doesn't alert: backend / TWS / algo-stopped
alerts wait 3 minutes (`DN_GRACE_SECONDS`), and a missing or doubled stop waits 20 seconds
(`DN_PROT_GRACE_SECONDS`): an algo's own exit leaves a position without a stop for a few seconds.

Make a **private** server just for yourself:

1. In Discord, **+ (Add a Server) → Create My Own → For me and my friends**.
2. Create four text channels: `fills`, `highlights`, `alerts`, `claude-updates`.
3. For each channel: ⚙ **Edit Channel → Integrations → Webhooks → New Webhook →
   Copy Webhook URL**. It looks like `https://discord.com/api/webhooks/<id>/<token>`.
4. Paste the four URLs into `.env`, with no quotes or spaces:

   ```
   DISCORD_WEBHOOK_FILLS=https://discord.com/api/webhooks/...
   DISCORD_WEBHOOK_HIGHLIGHTS=https://discord.com/api/webhooks/...
   DISCORD_WEBHOOK_ALERTS=https://discord.com/api/webhooks/...
   DISCORD_WEBHOOK_CLAUDE=https://discord.com/api/webhooks/...
   ```

   Treat them as secrets: anyone holding a URL can post to that channel. A
   channel whose URL is empty is skipped, so you can start with just `alerts`.
5. Start the notifier: **Data recorders → Discord Notifier → Start** on the
   dashboard, or `python backend/algo/utils/discord_notifier.py`.
6. Test it: `python backend/algo/utils/discord_notifier.py note "hello"` posts
   to `claude-updates`.
7. On your phone install the Discord app and set notifications per channel:
   *alerts* on for everything, *fills* and *highlights* as you like.

Options (`.env`, defaults shown): `DN_POLL_SECONDS=5`,
`DN_HIGHLIGHT_HOURS=4,21`, `DN_REALERT_MINUTES=30`, `DN_GRACE_SECONDS=180`, `DN_PROT_GRACE_SECONDS=20`, `DN_DAILY_LOSS_ALERT=750` (0 = off), `DN_DAILY_LOSS_GRACE_SECONDS=30`, `DN_IB_REQUESTS_ALERT=200` (0 = off).

## Claude, phone and the research loop (optional)

**Claude app / Claude Code (MCP).** Set-up step by step, the tools and what protects you:
[Interactive Brokers MCP server for Claude](mcp-server.md). [Claude Code](https://claude.com/claude-code)
reads `.mcp.json` and starts the `ibkr` MCP server with `.venv/bin/python`, so
Claude can read the account, quote, preview and place orders (always asking
you first) and see which algos own which symbols. For the Claude desktop app,
add the same server to its MCP config with the full path to `.venv/bin/python`
and `backend/mcp_server.py`. MCP servers run the code checked out when they
start: after pulling or switching branches, quit and reopen the app (⌘Q) or run
`/mcp` in Claude Code.

**Trade from your phone.**

The IBKR tools are a local MCP server, so the Claude phone app can't reach
them directly. Instead, run a Claude Code session on this Mac and drive it
from the phone with **Remote Control** — nothing is exposed to the internet.

```bash
./start.sh remote            # or: ./start.sh remote my-session-name
```

This starts `claude --remote-control` in the project (so it loads the `ibkr`
MCP server from `.mcp.json`) under `caffeinate`, which keeps the Mac from
sleeping while the session is open. Then open the Claude app on your phone,
find the session (named `ibkr-desk` by default) and trade as you would at the
desk: Claude checks `get_status` first, warns if an algo owns the symbol or
market data isn't live, and confirms before every order. Orders are tagged
`manual:mcp`, so the algos never adopt them. End the session with Ctrl+C.

Keep in mind:

- **The Mac, TWS/Gateway and the session must stay up.** On battery,
  `caffeinate -s` doesn't prevent sleep — keep it plugged in. TWS logs off /
  restarts daily; enable *Auto restart* in TWS (Configure → Lock and Exit) so
  it comes back without a manual login (the MCP server reconnects on its own).
- **Don't open the IBKR mobile app on the same username** while trading this
  way: IBKR gives market data to one session at a time, so TWS would fall
  back to delayed prices and the algos pause (the dashboard shows a red
  banner). Use a second IBKR username for the phone app if you need both.

**Hourly strategy research.**

`/ibclient-research` (`.claude/commands/ibclient-research.md`) runs one
research iteration:
1. Pick an untested idea.
2. Backtest it against the unchanged algo, tuning on earlier data and judging
   on later data.
3. Open a PR only if the change holds up out of sample after fees.

It keeps a log of what it tested, so ideas aren't retried. It can trade and
start or stop algos on paper, but it never touches a live account and never
merges PRs. To run it every hour, open Claude Code in the project and type:

```
/loop 1h /ibclient-research
```

The loop lives in that Claude Code session: it stops when the session or IDE
closes, and expires after 7 days, so run the command again after a restart.
Add a direction after the command name to steer it, for example
`/loop 1h /ibclient-research — first fetch 2 years of 1-min bars for SPY/QQQ`.
Results land in `backend/backtest/results/` and as PRs to review.

## The dashboard on your phone (Tailscale, optional)

The dashboard's dev server forwards `/api` to the backend (`frontend/vite.config.js`), so the page
needs only one address and the backend stays on `127.0.0.1`. [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve)
gives that address to your own devices over HTTPS, and to nobody else:

1. Install Tailscale on the Mac and on the phone, and sign in to **the same account** on both.
2. In the admin console's DNS page, turn on **MagicDNS** and **HTTPS Certificates**.
3. On the Mac, with `./start.sh start` running: `tailscale serve --bg 5173`. It prints the address,
   `https://<machine>.<tailnet>.ts.net`; open it on the phone (Tailscale on).
   `tailscale serve status` shows it, `tailscale serve reset` stops it; `--bg` keeps it across restarts.

The dashboard has no login and can place orders and flatten everything: every device on your
tailnet can use it. Never `tailscale funnel` it (that is public on the internet). The Mac must stay
awake (`caffeinate`, as `./start.sh remote` does). The dev server accepts `*.ts.net` host names
(`server.allowedHosts`) and refuses others.

## Docker

The image runs **only the backend API** (the dashboard, the algos and the MCP
server run on the host). Python 3.15 (the project's one version), non-root user; CI builds it on every push.

```bash
docker build -t ibclient .
docker run -d --name ibclient -p 8000:8000 \
  -e IB_HOST=host.docker.internal \
  -v "$(pwd)/backend/config.json:/app/backend/config.json" \
  -v "$(pwd)/.env:/app/.env" \
  ibclient
```

The backend answers only the host names in `API_ALLOWED_HOSTS` (default `localhost,127.0.0.1,[::1],.ts.net`;
a leading `.` matches the suffix): reached as anything else (another machine's name for it, a LAN address),
add that name there, or requests get a 400.

The container has to reach TWS / Gateway on the host:

- **macOS / Windows (Docker Desktop):** `host.docker.internal` as above. In TWS
  turn **off** *Allow connections from localhost only* and add the Docker
  network's address to *Trusted IPs* (Docker Desktop's gateway, often
  `192.168.65.1`), or the API refuses the connection.
- **Linux:** add `--network host` instead of `-p` / `IB_HOST`, and keep
  `127.0.0.1` as the host.

Check it with `curl localhost:8000/health` (`ib_connected` is true once TWS
accepts the connection). Local data (`backend/backtest/data`, logs) is not part
of the image: mount a volume if you want the container to keep it.

## Configuration

`backend/config.json`:

```json
{
  "quick_order_amount": 500,
  "paper_trading": { "host": "127.0.0.1", "port": 7497, "client_id": 1 },
  "live_trading":  { "host": "127.0.0.1", "port": 7496, "client_id": 2 },
  "default_mode": "paper_trading",
  "watchlists": {}
}
```

## Troubleshooting

**Connection refused** — TWS/Gateway not running, API not enabled, or the
port in `config.json` doesn't match TWS.

**"Client id already in use"** — MCP servers take the first free id of
101-110 automatically; if you run two backends, give each its own
`IB_CLIENT_ID`.

**Red "Another session is logged in" banner / "TWS session connected from a
different IP"** — the same IBKR username is logged in elsewhere (usually the
IBKR mobile app): live prices go delayed and history/scanner are refused, so
the algos pause. Use the app's *Log Out* (closing it isn't enough), or give
the phone its own IBKR username.

**MCP tools missing or stale in the Claude app** — its MCP servers run the
code that was checked out when they started. After pulling or switching
branches, quit and reopen the Claude app (⌘Q) or run `/mcp` in Claude Code.

**`/health` says `ib_connected: false` right after start** — TWS isn't logged
in, the API isn't enabled (step 3), or the port differs: TWS paper 7497, TWS
live 7496, Gateway paper 4002, Gateway live 4001. The backend keeps retrying,
so fixing TWS is enough; no restart needed.

**The phone shows a 502 while the dashboard opens on the Mac** — Tailscale
forwards to `127.0.0.1:5173` (`tailscale serve status` names it), and nothing
listens there. `lsof -nP -iTCP:5173 -sTCP:LISTEN` should show `127.0.0.1:5173`;
if it shows only `[::1]:5173`, the page's server runs an old `vite.config.js`:
pull and run `./start.sh restart`. Use the full `*.ts.net` address: the short
machine name is refused.

**Quotes are delayed / `data_type` is not live / algos "paused"** — no
real-time subscription (step 2), or the same IBKR username is logged in
elsewhere (mobile app, Client Portal). Check `market_data` in `/health`.

**An order sits "PendingSubmit" and nothing happens** — TWS is showing a
confirmation popup. Click it away, and turn on *Bypass Order Precautions for
API Orders* (step 3) on paper.

**Every order is rejected** — *Read-Only API* is on in TWS (step 3), or the
account isn't allowed to trade that product (options, extended hours,
overnight need permissions in Client Portal).

**Orders rejected outside RTH** — IBKR rejects plain market orders in
extended hours. Use limit orders with `outside_rth: true` (the close
endpoints and algos already handle this).
