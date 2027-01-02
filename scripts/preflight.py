#!/usr/bin/env python3
"""Pre-open check: is the platform ready for a trading session? Read-only, no orders, no changes.

Usage: scripts/preflight.py [--backend URL] [--min-free-gb 10] [--skip-aws]
Exit status 1 if anything is FAIL (not paper, IB down, disk nearly full); WARN lines need a look.

Checks: TWS answers the open-order list; /health is paper_trading with a DU account and IB connected; the portfolio holds every
position TWS reports (else /positions answers 503); market data live; every algo
and recorder that should run is running, not stale and not on an outdated env or older code; the
dashboard opens, also at the address `tailscale serve` gives the phone; free disk;
the S3 backup settings, the credentials of the upload profile, a root default AWS profile; and
that the last after-close / tick-close S3 sync was recent and without FAILED lines; and that the
commissions of the last saved paper day look like the plan in IB_PRICING (a plan switch takes a
day, and a paper account may keep its own); and that the last tick day's after-close `tickcheck`
had no FAIL.
"""

import argparse
import contextlib
import glob
import http.client
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from datetime import date, datetime
from urllib.parse import urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
from backtest.redact import mask  # noqa: E402

from app.core.orders.routing import EARLY_ENABLED, EARLY_SESSION_SERVER_VERSION  # noqa: E402

OK, WARN, FAIL = "OK", "WARN", "FAIL"


# By number, as `tailscale serve --bg 5173` forwards to it: "localhost" can also be the IPv6 address.
DASHBOARD = "http://127.0.0.1:5173"
# The command, or the one inside the Mac app.
TAILSCALE = ("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale")


def get_json(url: str):
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.load(r)


def check_open_orders(backend: str, get=get_json) -> list[tuple[str, str]]:
    """Asks for the open-order list itself: /health only knows of an unanswered one when something
    else has asked, and closing a position is refused while TWS doesn't answer."""
    try:
        get(backend + "/orders/open")
    except Exception as e:
        return [
            (
                FAIL,
                f"open-order list not read ({type(e).__name__}: {e}): closing a position is refused "
                "(cancel-all and close-all still work; restart TWS if it stays)",
            )
        ]
    return [(OK, "TWS answers the open-order list")]


def status_of(url: str) -> int | None:
    """The HTTP status ``url`` answers with; None when nothing answers there. Not urlopen: that goes
    wherever the answer sends it (a redirect) and through the system's proxy."""
    to = urlsplit(url)
    link = http.client.HTTPSConnection if to.scheme == "https" else http.client.HTTPConnection
    try:
        with contextlib.closing(link(to.netloc, timeout=10)) as c:
            c.request("GET", to.path)
            return c.getresponse().status
    except OSError, http.client.HTTPException:
        return None


def tailscale_serve() -> dict:
    """What `tailscale serve` shows to the tailnet; {} without Tailscale."""
    for cli in TAILSCALE:
        try:
            r = subprocess.run(
                [cli, "serve", "status", "--json"], capture_output=True, text=True, timeout=10
            )
            return json.loads(r.stdout) or {}
        except OSError, subprocess.TimeoutExpired, ValueError:
            continue
    return {}


def phone_addresses(serve: dict) -> list[str]:
    """The addresses at which `tailscale serve` forwards to the dashboard."""
    out = []
    for host, web in (serve.get("Web") or {}).items():
        target = ((web.get("Handlers") or {}).get("/") or {}).get("Proxy") or ""
        if urlsplit(target).port == urlsplit(DASHBOARD).port:
            plain = ((serve.get("TCP") or {}).get(host.rpartition(":")[2]) or {}).get("HTTP")
            out.append(f"{'http' if plain else 'https'}://{host}")
    return out


def check_dashboard(get=status_of, serve=tailscale_serve) -> list[tuple[str, str]]:
    """The page, its way to the backend, and both through the address the phone uses. A page server
    listening on [::1] only opens on this computer and is a 502 on the phone (2026-12-20..24)."""
    page, api = get(f"{DASHBOARD}/"), get(f"{DASHBOARD}/api/health")
    if page is None:
        return [(WARN, f"dashboard: nothing answers at {DASHBOARD} (logs/frontend.log)")]
    if page != 200 or api != 200:
        return [(WARN, f"dashboard: the page answers {page}, the backend through it {api}")]
    out = [(OK, "dashboard opens")]
    for url in phone_addresses(serve()):  # the address itself isn't printed: it names the tailnet
        got = get(f"{url}/api/health")
        out.append(
            (OK, "dashboard opens at its Tailscale address (the phone's)")
            if got == 200
            else (WARN, f"dashboard at its Tailscale address (the phone's): {got or 'no answer'}")
        )
    return out


def check_health(h: dict) -> list[tuple[str, str]]:
    out = []
    accounts = h.get("accounts") or []
    paper = h.get("mode") == "paper_trading" and any(a.startswith("DU") for a in accounts)
    out.append(
        (
            OK if paper else FAIL,
            f"mode {h.get('mode')}, accounts {', '.join(accounts) or 'none'}"
            + ("" if paper else " : NOT a paper account, do not act"),
        )
    )
    err = h.get("connect_error") or {}
    code, reason = err.get("code"), err.get("hint") or err.get("message")
    why = (f" : IB error {code}: {reason}" if code is not None else f" : {reason}") if err else ""
    out.append(
        (OK if h.get("ib_connected") else FAIL, f"IB connected: {h.get('ib_connected')}{why}")
    )
    sv = h.get("server_version")
    if sv is not None:
        ok = sv >= EARLY_SESSION_SERVER_VERSION
        out.append(
            (OK, f"TWS API server version {sv}")
            if ok
            else (
                FAIL if EARLY_ENABLED else WARN,
                f"TWS API server version {sv} < {EARLY_SESSION_SERVER_VERSION} (TWS 10.53): overnight "
                "orders placed 20:00-21:00 ET carry includeEarly and are refused before they are sent; "
                "update TWS, or set IB_INCLUDE_EARLY=0 and restart the backend and the algos",
            )
        )
    pf = h.get("portfolio")
    if pf is not None:
        out.append(
            (OK, "portfolio synced with positions")
            if pf.get("synced")
            else (
                FAIL,
                f"portfolio misses held {', '.join(pf.get('missing') or [])} for "
                f"{pf.get('missing_s')} s: /positions answers 503 (restart the backend)",
            )
        )
    feed = h.get("news_feed")
    if feed is not None:
        down = feed.get("down") or {}
        sec = (feed.get("sec") or {}).get("on")
        out.append(
            (OK, "news feed: SEC filings and IB headlines")
            if sec and not down
            else (
                WARN,
                "news feed: "
                + "; ".join(
                    [f"{s} not read for {n / 60:.0f} min" for s, n in down.items()]
                    + ([] if sec else ["SEC filings are off (SEC_USER_AGENT)"])
                ),
            )
        )
    md = h.get("market_data") or {}
    lines = md.get("lines") or {}
    out.append(
        (
            OK if md.get("live") else WARN,
            f"market data live: {md.get('live')} (blocked {md.get('blocked') or 'none'}), "
            f"session {h.get('session')}, lines {lines.get('used', '?')}/{lines.get('limit', '?')}",
        )
    )
    return out


def check_algos(rows: list[dict]) -> list[tuple[str, str]]:
    out, down, stale_env, stale_code, stale_rec = [], [], [], [], []
    for a in rows:
        if a.get("stage") == "retired" or (a.get("stage") == "idea" and not a.get("running")):
            continue  # an idea isn't expected to run yet
        if not a.get("running"):
            down.append(a["key"])
            continue
        if a.get("run_env_stale"):
            stale_env.append(a["key"])
        if a.get("code_stale"):
            stale_code.append(a["key"])
        if (a.get("recording") or {}).get("stale"):
            stale_rec.append(a["key"])
    running = sum(1 for a in rows if a.get("running"))
    out.append(
        (
            OK if not down else WARN,
            f"{running} running" + (f", not running: {', '.join(down)}" if down else ""),
        )
    )
    if stale_env:
        out.append((WARN, f"restart to apply new settings: {', '.join(stale_env)}"))
    if stale_code:
        out.append((WARN, f"run older code than the checkout: {', '.join(stale_code)}"))
    if stale_rec:
        out.append((WARN, f"recorder quiet longer than expected: {', '.join(stale_rec)}"))
    return out


def check_private(problems: list[str]) -> list[tuple[str, str]]:
    """What the backend left out of the private algos' registry, without stopping for it."""
    return [(FAIL, f"private algos: {p}") for p in problems]


def check_disk(free_gb: float, min_free: float) -> list[tuple[str, str]]:
    level = OK if free_gb >= min_free else (FAIL if free_gb < min_free / 3 else WARN)
    return [(level, f"{free_gb:.1f} GB free on the repo disk (warn below {min_free:g})")]


# Files holding a `data --sync` run, in the order they run within a day folder: the tick close at
# 00:41 (scripts/tick_close.sh), the after-close (after_close.sh step 9), a retry by hand after it.
SYNC_RUNS = ("ticks_close.txt", "s3_sync.txt", "s3_sync_retry.txt")
SYNC_LINE = ("ok:", "unchanged:", "FAILED", "skipped")


def _newest_sync(days: list[str]) -> tuple[str, str] | None:
    """The newest (day, file) whose text holds a sync run: both routines sync everything, so a
    clean tick close supersedes the failures of an earlier after-close sync (12-18's failed
    uploads, retried clean, warned until the next weekday's after-close)."""
    for d in reversed(days):
        for name in reversed(SYNC_RUNS):
            f = os.path.join(d, name)
            if not os.path.exists(f):
                continue
            with open(f) as fh:
                if any(line.startswith(SYNC_LINE) for line in fh.read().splitlines()):
                    return d, f
    return None


def check_last_sync(root: str, today: date, max_age_days: int = 3) -> list[tuple[str, str]]:
    out = []
    days = sorted(glob.glob(os.path.join(root, "backtest", "results", "after_close", "20*-*-*")))
    for name in ("s3_sync.txt", "ticks_close.txt"):
        if name == "s3_sync.txt":
            newest = _newest_sync(days)
            files = [newest] if newest else []
        else:
            files = [
                (d, os.path.join(d, name)) for d in days if os.path.exists(os.path.join(d, name))
            ]
        if not files:
            out.append(
                (WARN, f"no {name} yet (the S3 sync has not run, or the settings are not in .env)")
            )
            continue
        d, f = files[-1]
        name = ("S3 sync, newest run: " if name == "s3_sync.txt" else "") + os.path.basename(f)
        age = (today - date.fromisoformat(os.path.basename(d))).days
        with open(f) as fh:
            text = fh.read()
        bad = [line for line in text.splitlines() if line.startswith("FAILED")]
        # "skipped: ... not set (.env)" = the whole sync; the tick close writes it after its own lines.
        # "skipped (nothing to archive): <set>" is one empty set of a normal run
        skipped = [line for line in text.splitlines() if line.startswith("skipped:")]
        if skipped:
            out.append((WARN, f"{name} of {os.path.basename(d)}: {skipped[0][:90]}"))
        elif bad:
            out.append(
                (
                    WARN,
                    f"{name} of {os.path.basename(d)}: {len(bad)} FAILED line(s), first: {bad[0][:90]}",
                )
            )
        else:
            out.append(
                (
                    OK if age <= max_age_days else WARN,
                    f"{name} of {os.path.basename(d)} ({age} d ago), no failures",
                )
            )
    return out


def check_last_tickcheck(root: str) -> list[tuple[str, str]]:
    """The newest after-close tickcheck.txt: WARN when it didn't end with exit 0 (a recorder
    problem to fix before the open; that day is left out of the tick judges)."""
    days = sorted(glob.glob(os.path.join(root, "backtest", "results", "after_close", "20*-*-*")))
    files = [os.path.join(d, "tickcheck.txt") for d in days]
    files = [f for f in files if os.path.exists(f)]
    if not files:
        return []  # no tick day checked yet: nothing to say
    f = files[-1]
    day = os.path.basename(os.path.dirname(f))
    with open(f) as fh:
        lines = fh.read().splitlines()
    last = lines[-1].strip() if lines else ""
    if last == "exit 0":
        warns = sum(1 for line in lines if line.lstrip().startswith("[WARN]"))
        return [(OK, f"tickcheck of {day}: no FAIL ({warns} WARN line(s))")]
    fails = [line.strip() for line in lines if line.lstrip().startswith("[FAIL]")]
    first = f", first: {fails[0][:90]}" if fails else ""
    return [(WARN, f"tickcheck of {day}: {last or 'empty'}, {len(fails)} FAIL line(s){first}")]


FREE_ORDERS_MAX = (
    2  # $0 orders a day may hold unremarked (12-18: 2 of 190, the only ones in 19 days)
)
FREE_ORDERS_SHARE = 0.02  # ... or this share of the day's orders, if that is more


def check_pricing(fills: list[dict], plan: str) -> list[tuple[str, str]]:
    """Fixed charges every order max($1, $0.005 a share), to the cent, plus the SEC fee on a sale
    (about 2 cents per $1,000), at most 1% of the order's value; tiered charges many orders under $1. ``fills``: one saved day's
    executions (stock only are used). An order billed $0 fits neither plan (12-18: two ttr LVHI fills): it is left out
    of the comparison and counted in the line, so one such order can't make a fixed day read as tiered. More than ``FREE_ORDERS_MAX`` / ``FREE_ORDERS_SHARE`` of
    them, or nothing but them, is a WARN: IB's commission reports themselves are then in doubt."""
    orders: dict = {}
    for f in fills:
        if f.get("secType", "STK") != "STK" or f.get("commission") is None:
            continue
        o = orders.setdefault(f.get("permId") or f.get("orderId"), [0.0, 0.0, 0.0, 0.0])
        value = float(f["shares"]) * float(f.get("price") or 0)
        o[0] += float(f["shares"])
        o[1] += float(f["commission"])
        o[2] += value if f.get("side") == "SLD" else 0.0
        o[3] += value
    total = len(orders)
    free = {k for k, o in orders.items() if o[1] == 0}
    for k in free:
        del orders[k]
    note = f" ({len(free)} order(s) billed $0 left out)" if free else ""
    many: list[tuple[str, str]] = []
    if free and (not orders or len(free) > max(FREE_ORDERS_MAX, FREE_ORDERS_SHARE * total)):
        many = [
            (
                WARN,
                f"commissions: {len(free)} of the last saved day's {total} orders billed $0: check "
                "them against IB's statement; if they were charged, net P&L is overstated",
            )
        ]
    if not orders:
        return many or [
            (OK, f"pricing: IB_PRICING={plan}; no saved fills with commissions to compare{note}")
        ]

    def fixed(
        sh: float, value: float
    ) -> float:  # capped at 1% of the value when the price is known
        fee = max(1.0, 0.005 * sh)
        return min(fee, 0.01 * value) if value else fee

    stock = [
        f
        for f in fills
        if f.get("secType", "STK") == "STK" and (f.get("permId") or f.get("orderId")) not in free
    ]
    known = [f["liquidity"] for f in stock if f.get("liquidity")]
    mix = (
        [
            (
                OK,
                f"liquidity: {known.count('add')} of {len(known)} stock fills added liquidity "
                f"(rebated on Tiered), {known.count('remove')} removed it, "
                f"{known.count('routed')} routed",
            )
        ]
        if known
        else []
    )

    mix = many + mix
    looks_fixed = all(
        -0.011 < c - fixed(sh, value) < 0.011 + 3e-5 * sold
        for sh, c, sold, value in orders.values()
    )
    seen = "fixed" if looks_fixed else "tiered"
    if seen == "tiered" and known:
        mix.append(tiered_model_check(stock))
    if seen == plan:
        return [
            (
                OK,
                f"pricing: IB_PRICING={plan}, the last saved day's {len(orders)} orders agree{note}",
            ),
            *mix,
        ]
    return [
        (
            WARN,
            f"pricing: IB_PRICING={plan} but the last saved day's {len(orders)} orders look {seen}{note}: "
            "break-even stops and backtests use the wrong fees (a switch takes effect the next day)",
        ),
        *mix,
    ]


TIERED_MODEL_TOLERANCE = 0.10  # share of the day's charged commissions


def tiered_model_check(stock: list[dict]) -> tuple[str, str]:
    """IB's tiered charges per order vs ``costs.order_cost`` from each fill's liquidity: the
    model prices break-even stops and backtests once IB_PRICING=tiered. WARN when the day's
    total is off by more than ``TIERED_MODEL_TOLERANCE``."""
    from app.core.orders import costs

    orders: dict = {}
    for f in stock:
        if f.get("commission") is not None:
            orders.setdefault(f.get("permId") or f.get("orderId"), []).append(f)
    rows = []
    for fs in orders.values():
        charged = sum(float(f["commission"]) for f in fs)
        shares = sum(float(f["shares"]) for f in fs)
        rows.append((charged, costs.order_cost(fs, "tiered"), fs[0].get("symbol", "?"), shares))
    charged = sum(r[0] for r in rows)
    model = sum(r[1] for r in rows)
    errs = sorted(abs(c - m) for c, m, _, _ in rows)
    c, m, sym, sh = max(rows, key=lambda r: abs(r[0] - r[1]))
    off = (charged - model) / charged if charged else 0.0
    text = (
        f"tiered model: {len(rows)} orders charged ${charged:.2f} vs modelled ${model:.2f} "
        f"({off:+.0%}); median |error| ${errs[len(errs) // 2]:.3f}, "
        f"{sum(e < 0.011 for e in errs)} within 1 cent; worst {sym} {sh:g} sh: "
        f"${c:.3f} charged, ${m:.3f} modelled"
    )
    if abs(off) > TIERED_MODEL_TOLERANCE:
        return WARN, text + " (fix app/core/orders/costs.py before setting IB_PRICING=tiered)"
    return OK, text


def check_stop_quotes(days: list[tuple[str, list[dict]]], min_n: int = 3) -> list[tuple[str, str]]:
    """Stop fills saved without the quote streaming at the stop (``stopBid``), per owner: the last
    saved day against the owner's previous saved days. Some owners never hold a quote line when
    their stop fills (ORB, VWAP), so only a drop counts: on 2026-12-08 IB re-sent the day's stop
    fills and the recorder overwrote 15 of top trade rate's quotes, unseen for 9 days. ``days``:
    (day, executions) oldest first, the last one checked."""

    def by_owner(fills):
        out: dict[str, list[int]] = {}
        for f in fills:
            if f.get("secType", "STK") == "STK" and f.get("stopOrderType"):
                c = out.setdefault(f.get("orderRef") or "?", [0, 0])
                c[0] += 1
                c[1] += f.get("stopBid") is None
        return out

    if not days:
        return []
    day, last = days[-1]
    before: dict[str, list[int]] = {}
    for _, fills in days[:-1]:
        for owner, (n, miss) in by_owner(fills).items():
            b = before.setdefault(owner, [0, 0])
            b[0] += n
            b[1] += miss
    drops = []
    for owner, (n, miss) in sorted(by_owner(last).items()):
        bn, bmiss = before.get(owner, (0, 0))
        if miss >= min_n and bn and miss / n - bmiss / bn >= 0.5:
            drops.append(f"{owner} {miss} of {n} (before: {bmiss} of {bn})")
    if drops:
        return [
            (
                WARN,
                f"stop quotes {day}: stop fills saved without their stop quote: "
                + "; ".join(drops),
            )
        ]
    return [(OK, f"stop quotes {day}: no owner lost its stop quotes")]


def last_saved_days(backend: str, n: int = 6) -> list[tuple[str, list[dict]]]:
    """The last ``n`` saved days' executions, oldest first."""
    out = []
    for path in sorted(
        glob.glob(os.path.join(backend, "backtest/data/executions/20??-??-??.json"))
    )[-n:]:
        with open(path) as fh:
            data = json.load(fh)
        out.append((os.path.basename(path)[:-5], data if isinstance(data, list) else []))
    return out


def last_saved_fills(backend: str) -> list[dict]:
    days = sorted(glob.glob(os.path.join(backend, "backtest/data/executions/20??-??-??.json")))
    if not days:
        return []
    with open(days[-1]) as fh:
        data = json.load(fh)
    return data if isinstance(data, list) else []


def aws(args: list[str]) -> tuple[int, str]:
    try:
        r = subprocess.run(["aws", *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return r.returncode, (r.stdout or r.stderr).strip()


def check_aws(cfg: dict, runner=aws) -> list[tuple[str, str]]:
    if not cfg.get("TICK_S3_BUCKET"):
        return [
            (WARN, "S3 backup not configured (TICK_S3_BUCKET / AWS_PROFILE / AWS_REGION in .env)")
        ]
    missing = [k for k in ("AWS_PROFILE", "AWS_REGION") if not cfg.get(k)]
    if missing:
        return [(WARN, f"S3 backup: {', '.join(missing)} missing in .env")]
    out = []
    rc, text = runner(
        [
            "sts",
            "get-caller-identity",
            "--profile",
            cfg["AWS_PROFILE"],
            "--query",
            "Arn",
            "--output",
            "text",
        ]
    )
    arn = text.replace("\n", " ")
    out.append(
        (
            OK if rc == 0 and ":root" not in arn else FAIL,
            f"upload profile {cfg['AWS_PROFILE']}: "
            + (arn.split("/")[-1] if rc == 0 else f"credentials fail ({text[:60]})")
            + (" : this is ROOT, use an upload-only user" if ":root" in arn else ""),
        )
    )
    rc, text = runner(["sts", "get-caller-identity", "--query", "Arn", "--output", "text"])
    if rc == 0 and text.endswith(":root"):
        out.append(
            (
                WARN,
                "the default AWS profile is the root user: create an admin IAM user and delete the root access keys",
            )
        )
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--backend", default=os.environ.get("BACKEND_URL", "http://localhost:8000"))
    ap.add_argument("--min-free-gb", type=float, default=10.0)
    ap.add_argument("--skip-aws", action="store_true")
    args = ap.parse_args()
    results: list[tuple[str, str]] = []
    try:
        results += check_health(get_json(args.backend + "/health"))
        results += check_open_orders(args.backend)
        results += check_algos(get_json(args.backend + "/algos/")["data"])
    except Exception as e:  # unreachable backend is the first thing to know
        results.append((FAIL, f"backend {args.backend} not answering: {type(e).__name__}: {e}"))
    from app.core.private_algos import REGISTRY

    results += check_private(REGISTRY.problems)
    try:
        results += check_dashboard()
    except Exception as e:  # Tailscale may answer in another shape one day: the rest goes on
        results.append((WARN, f"dashboard not checked: {type(e).__name__}"))
    results += check_disk(shutil.disk_usage(ROOT).free / 1e9, args.min_free_gb)
    from app.core.orders import costs

    results += check_pricing(last_saved_fills(os.path.join(ROOT, "backend")), costs.PLAN)
    results += check_stop_quotes(last_saved_days(os.path.join(ROOT, "backend")))
    results += check_last_tickcheck(os.path.join(ROOT, "backend"))
    if not args.skip_aws:
        from backtest import offsite

        results += check_aws(offsite.settings())
        results += check_last_sync(os.path.join(ROOT, "backend"), datetime.now().date())
    for level, text in results:
        print(mask(f"[{level:4s}] {text}"))
    fails = sum(1 for level, _ in results if level == FAIL)
    warns = sum(1 for level, _ in results if level == WARN)
    print(f"\n{fails} FAIL, {warns} WARN")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
