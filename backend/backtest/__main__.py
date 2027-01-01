"""Command line: ``python -m backtest <command>`` from ``backend/``.

    fetch   pull 1-minute bars from the running backend into the data folder
    gen     generate made-up bars (to try the tooling without IB)
    info    what the data folder holds
    run     one backtest
    sweep   a grid of parameter values, ranked
    edge    measure the book's real edge from recorded Level 2 data
    calibrate  compare the simulator's book with the recorded ones
    spreads    compare the simulator's quoted spread with recorded quotes, by session

See backtest/README.md.
"""

import argparse
import ast
import csv
import itertools
import json
import os
import sys
import time as wall
from collections import Counter
from datetime import date, datetime, time, timedelta

from app.core.market_calendar import NY
from app.core.orders.order_tags import algo_ref
from backtest import DATA_DIR, RESULTS_DIR
from backtest.bars import DataStore
from backtest.daily import engine as daily
from backtest.daily import factors
from backtest.daily import strategies as daily_strategies
from backtest.performance import edge, exits, reconcile, scorecard
from backtest.recordings import quotes, scans
from backtest.sim import calibrate, report, runner
from backtest.sim.synth import MarketSim, SimParams
from backtest.sources import fetch, futures_data, news
from backtest.sources.universe import Membership

from .book import BOOK_DIR


def _value(text: str):
    try:
        return ast.literal_eval(text)
    except ValueError, SyntaxError:
        return text


def _assignments(items: list[str], many: bool) -> dict:
    """NAME=value pairs; with ``many`` each value is a comma-separated list."""
    out = {}
    for item in items or []:
        name, sep, text = item.partition("=")
        if not sep or not name:
            raise SystemExit(f"expected NAME=value, got {item!r}")
        if not many:
            out[name] = text if name.startswith("env.") else _value(text)
        else:
            values = _value(text)
            out[name] = list(values) if isinstance(values, (tuple, list)) else [values]
    return out


def _hours(text: str) -> tuple[time, time]:
    try:
        start, end = (time.fromisoformat(part) for part in text.split("-"))
    except ValueError:
        raise SystemExit(f"--hours must look like 09:25-16:05, got {text!r}") from None
    return start, end


def _tasks(args, combos: list[dict], out_dir: str | None) -> tuple[list[dict], list]:
    store = DataStore(args.data)
    start = date.fromisoformat(args.start) if args.start else date.min
    end = date.fromisoformat(args.end) if args.end else date.max
    continuous = args.continuous or args.algo in runner.MULTI_DAY
    spans = runner.windows(store, start, end, _hours(args.hours), continuous)
    if continuous and spans:
        print(runner.CONTINUOUS_HOURS_NOTE.format(hours=args.hours), file=sys.stderr)
    if not spans:
        raise SystemExit(
            f"no 1-minute bars in {args.data} for that range — run `fetch` (or `gen`) first"
        )
    for combo in combos:
        runner.split_overrides(combo)  # fail on a bad sim.* name before starting workers
    tasks = [
        {
            "algo": args.algo,
            "data_dir": args.data,
            "news_dir": getattr(args, "news_dir", news.NEWS_DIR),
            "scans_dir": getattr(args, "scans_dir", scans.SCAN_DIR),
            "books_dir": getattr(args, "books_dir", None),
            "label": label,
            "start": t0,
            "end": t1,
            "combo": i,
            "overrides": combo,
            "out_dir": os.path.join(out_dir, label) if out_dir else None,
        }
        for i, combo in enumerate(combos)
        for label, t0, t1 in spans
    ]
    return tasks, spans


def _settings(args, overrides: dict) -> dict:
    return runner.settings(
        overrides,
        args.data,
        getattr(args, "books_dir", None),
        getattr(args, "scans_dir", scans.SCAN_DIR),
    )


def _combine(results: list[dict]) -> dict:
    trades = [t for r in results for t in r["trades"]]
    open_rows = [t for r in results for t in r["open"]]
    summary = report.summarize(trades, open_rows)
    screener = Counter()
    for r in results:
        screener.update(r.get("screener") or {})
    if screener["recorded"] or screener["fixed"]:
        summary["screener"] = dict(screener)
    books = Counter()
    for r in results:
        books.update(r.get("books") or {})
    if books:
        summary["books"] = dict(books)
    return {
        "summary": summary,
        "trades": trades,
        "open": open_rows,
        "journal": [row for r in results for row in r["journal"]],
        "errors": [f"{r['label']}: {r['error']}" for r in results if r["error"]],
    }


def _write_csv(path: str, rows: list[dict]) -> None:
    if not rows:
        return
    names = list(dict.fromkeys(k for row in rows for k in row))
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=names)
        writer.writeheader()
        writer.writerows(rows)


def _out_dir(args, kind: str) -> str:
    path = args.out or os.path.join(
        RESULTS_DIR, f"{args.algo}_{kind}_{datetime.now():%Y%m%d_%H%M%S}"
    )
    os.makedirs(path, exist_ok=True)
    return path


def cmd_run(args) -> None:
    overrides = _assignments(args.set, many=False)
    out = _out_dir(args, "run")
    tasks, spans = _tasks(args, [overrides], out)
    started = wall.monotonic()
    done = []

    def progress(result: dict) -> None:
        done.append(result)
        pnl = sum(t["pnl"] for t in result["trades"])
        note = f"  ERROR {result['error']}" if result["error"] else ""
        print(f"  {result['label']}: {len(result['trades'])} trades {pnl:+.2f}{note}", flush=True)

    print(f"{args.algo}: {len(spans)} window(s), up to {args.jobs} workers by free memory")
    combined = _combine(runner.run_many(tasks, args.jobs, progress))
    print(report.format_summary(combined["summary"]))
    for error in combined["errors"]:
        print(f"  ERROR {error}")
    _write_csv(os.path.join(out, "trades.csv"), combined["trades"] + combined["open"])
    _write_csv(os.path.join(out, "journal.csv"), combined["journal"])
    with open(os.path.join(out, "summary.json"), "w") as f:
        json.dump(
            {
                "algo": args.algo,
                "overrides": overrides,
                **combined["summary"],
                "settings": _settings(args, overrides),
            },
            f,
            indent=1,
        )
    print(f"{wall.monotonic() - started:.1f}s | results in {out}")
    if combined["errors"]:
        sys.exit(1)


def cmd_sweep(args) -> None:
    fixed = _assignments(args.set, many=False)
    grid = _assignments(args.grid, many=True)
    if not grid:
        raise SystemExit("sweep needs at least one --grid NAME=v1,v2,...")
    names = list(grid)
    combos = [
        fixed | dict(zip(names, values, strict=True))
        for values in itertools.product(*grid.values())
    ]
    tasks, spans = _tasks(args, combos, None)
    print(
        f"{args.algo}: {len(combos)} combination(s) x {len(spans)} window(s) = "
        f"{len(tasks)} runs, up to {args.jobs} workers by free memory"
    )
    started = wall.monotonic()
    count = 0

    def progress(_result: dict) -> None:
        nonlocal count
        count += 1
        if count % max(1, len(tasks) // 20) == 0 or count == len(tasks):
            print(f"  {count}/{len(tasks)} runs  ({wall.monotonic() - started:.0f}s)", flush=True)

    results = runner.run_many(tasks, args.jobs, progress)
    rows = []
    for i, combo in enumerate(combos):
        combined = _combine([r for r in results if r["combo"] == i])
        rows.append(
            {
                "params": {n: combo[n] for n in names},
                "summary": combined["summary"],
                "errors": combined["errors"],
            }
        )
    rows.sort(key=lambda r: r["summary"]["net_pnl"], reverse=True)
    print(report.format_table(rows, names))
    errors = [e for r in rows for e in r["errors"]]
    for error in errors[:5]:
        print(f"  ERROR {error}")
    out = _out_dir(args, "sweep")
    flat = [
        r["params"] | {k: v for k, v in r["summary"].items() if not isinstance(v, dict)}
        for r in rows
    ]
    _write_csv(os.path.join(out, "sweep.csv"), flat)
    with open(os.path.join(out, "sweep.json"), "w") as f:
        settings = _settings(args, fixed) | {
            "grid": names
        }  # the grid's names vary per row (params)
        json.dump(
            {"algo": args.algo, "fixed": fixed, "settings": settings, "rows": rows}, f, indent=1
        )
    print(f"{wall.monotonic() - started:.1f}s | results in {out}")
    if errors:
        sys.exit(1)


def cmd_fetch(args) -> None:
    symbols = [s for s in (args.symbols or "").split(",") if s.strip()]
    indexes = [s for s in (args.index or "").split(",") if s.strip()]
    headlines = [s for s in (args.news or "").split(",") if s.strip()]
    scan_days = [s.strip() for s in (args.scans or "").split(",") if s.strip()]
    roots = [s.strip() for s in (args.futures or "").split(",") if s.strip()]
    if not (symbols or args.scanner or indexes or headlines or scan_days or roots):
        raise SystemExit(
            "fetch needs --symbols, --scanner, --index, --news, --scans and/or --futures"
        )
    if indexes and not args.daily:
        raise SystemExit('--index fetches daily bars only: add --daily, e.g. --daily "20 Y"')
    if headlines:
        news.fetch_news(args.backend, args.news_dir, headlines, args.news_providers)
    if scan_days:
        fetch_scans(args, scan_days)
    if roots:
        missed = futures_data.fetch(args.backend, roots, args.futures_dir)
        if missed:
            print("INCOMPLETE:\n  " + "\n  ".join(missed))
            if not (symbols or args.scanner or indexes):
                sys.exit(1)
    if not symbols and not args.scanner and not indexes:
        return
    end = None
    if args.end:
        try:
            end = date.fromisoformat(args.end)
        except ValueError:
            raise SystemExit(f"--end takes YYYY-MM-DD, got {args.end!r}") from None
    incomplete = fetch.fetch(
        DataStore(args.data),
        args.backend,
        symbols,
        20 if args.days is None else args.days,  # 0 = daily bars only, no 1-minute walk
        ext_hours=args.ext,
        quotes=args.quotes,
        daily=args.daily,
        adjusted=args.adjusted,
        scanner=args.scanner,
        indexes=indexes,
        index_exchange=args.index_exchange,
        end=end,
        update=args.update,
    )
    if incomplete:
        print("INCOMPLETE:\n  " + "\n  ".join(incomplete))
        sys.exit(1)


def fetch_scans(args, days: list[str], transport=None) -> None:
    """1-minute bars for every name a scan recorded, ending on the day it was
    recorded (``--days`` trading days, default one request = 5 days, so the
    day's bars come with a few days of history), daily bars once per name."""
    store, daily_done = DataStore(args.data), set()
    codes = [c.strip() for c in (args.scan_codes or "").split(",") if c.strip()]
    for text in days:
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise SystemExit(f"--scans takes YYYY-MM-DD days, got {text!r}") from None
        names = scans.symbols_on(args.scans_dir, day, codes)
        if not names:
            print(f"scans {day}: nothing recorded in {args.scans_dir}")
            continue
        print(f"scans {day}: {len(names)} recorded names")
        for daily_bars, group in (
            (args.daily, [s for s in names if s not in daily_done]),
            (None, [s for s in names if s in daily_done]),
        ):
            if group:
                fetch.fetch(
                    store,
                    args.backend,
                    group,
                    fetch.CHUNK_DAYS if args.days is None else args.days,
                    ext_hours=args.ext,
                    quotes=args.quotes,
                    daily=daily_bars,
                    adjusted=args.adjusted,
                    update=args.update,
                    end=day,
                    transport=transport,
                )
        daily_done.update(names)


def cmd_gen(args) -> None:
    end = date.fromisoformat(args.end) if args.end else datetime.now(NY).date() - timedelta(days=1)
    fetch.generate(DataStore(args.data), args.symbols.upper().split(","), args.days, end, args.seed)


def cmd_info(args) -> None:
    store = DataStore(args.data)
    symbols = store.symbols()
    if not symbols:
        print(f"no bars in {args.data}")
        return
    for symbol in symbols:
        days = store.days([symbol])
        daily = len(store.bars(symbol, "1day"))
        print(
            f"{symbol:<6} {len(store.bars(symbol)):>7} 1-min bars, {len(days)} day(s) "
            f"{days[0]}..{days[-1]}" + (f", {daily} daily bars" if daily else "")
        )


def cmd_splits(args) -> None:
    from backtest.sources import splits

    store = DataStore(args.data)
    symbols = (
        args.symbols.upper().split(",")
        if args.symbols
        else sorted({*store.symbols("1day"), *store.symbols()})
    )
    if not symbols:
        raise SystemExit(f"no bars in {args.data}")
    print("\n".join(splits.report(store, symbols, args.write)))


def cmd_edge(args) -> None:
    result = edge.measure(
        args.book,
        args.data,
        date.fromisoformat(args.start) if args.start else date.min,
        date.fromisoformat(args.end) if args.end else date.max,
        sim_horizon=args.horizon,
        enter=args.enter,
        last_min=args.last_min,
    )
    print(edge.format_report(result))
    if args.json:
        with open(args.json, "w") as f:
            json.dump(result, f, indent=1)


def cmd_daily(args) -> None:
    store = DataStore(args.data)
    specs = [args.strategy, *(args.vs or ["hold:SPY", "mix:SPY=0.6,AGG=0.4"])]
    built = []
    for i, spec in enumerate(specs):
        strategy, symbols = daily_strategies.build(spec, args.set if i == 0 else None)
        built.append((spec, strategy, symbols))
    needed = sorted(
        {s for _, _, syms in built for s in syms} | ({args.cash} if args.cash else set())
    )
    missing = [s for s in needed if not store.bars(s, "1day")]
    if missing:
        raise SystemExit(
            f"no daily bars for {', '.join(missing)} in {args.data}: "
            "fetch them with fetch --daily ... --adjusted"
        )
    start, end, split = (daily.parse_date(x) for x in (args.start, args.end, args.split))
    members = None
    if args.universe:
        members = Membership.load(args.universe)
        # Every member of the period that has bars here (warm-up included:
        # a member's history before it joined is fine to look at).
        ever = sorted(members.ever(start, end))
        with_bars = [s for s in ever if store.bars(s, "1day")]
        print(
            f"universe {args.universe}: {len(ever)} members in the period, "
            f"{len(with_bars)} with daily bars in {args.data}; "
            f"snapshots {members.first}..{members.last}"
        )
        needed = sorted({*needed, *with_bars})
    elif any(spec == "ew:members" for spec in specs):
        raise SystemExit("ew:members needs --universe")
    dates, prices = daily.load_prices(store, needed)
    if members and (thin := daily.suspect_members(store, with_bars, members, start, end)):
        print(
            f"warning: {daily.describe_members(thin, store)}"
            + ("; --drop-suspect leaves them out" if not args.drop_suspect else "; left out")
        )
        if args.drop_suspect:
            for symbol, *_ in thin:
                prices[symbol] = [None] * len(dates)
    if moves := daily.suspect_moves(dates, prices, members):
        print(
            ("warning: member " if members is not None else "warning: ")
            + daily.describe_moves(moves)
            + ("; --drop-suspect blanks those bars" if not args.drop_suspect else "; blanked")
        )
        if args.drop_suspect:
            daily.drop_moves(prices, dates, moves)
    periods = [("all", start, end)]
    if split:
        before = split - timedelta(days=1)
        periods = [("before split", start, before), ("after split", split, end), *periods]
    out, results = {}, {}
    for spec, strategy, _ in built:
        schedule = args.schedule if spec == args.strategy else "monthly"
        result = daily.backtest(
            dates, prices, strategy, start, end, schedule, args.cost_bps, args.cash or None, members
        )
        results[spec] = result
        out[spec] = {name: result.stats(a, b) for name, a, b in periods}
        for line in result.unpriced_warnings():
            print(f"warning: {spec}: {line}")
        if result.unpriced:
            out[spec]["unpriced"] = {
                s: {"days": n, "first": str(a), "last": str(b)}
                for s, (n, a, b) in result.unpriced.items()
            }
        if members is not None and spec == args.strategy and (cov := result.coverage_stats()):
            out[spec]["coverage"] = cov
            print(
                f"index members with a bar, per rebalance: min {cov['min']:.0%}, "
                f"median {cov['median']:.0%}, last {cov['last']:.0%} "
                "(the rest are delisted or unpriced: survivorship that remains)"
            )
    for name, a, b in periods:
        first = out[args.strategy][name]
        print(f"== {name}: {a or dates[0]}..{b or dates[-1]} ({first.get('days', 0)} days)")
        print(f"  {'':28s} {'CAGR':>7s} {'vol':>6s} {'Sharpe':>6s} {'maxDD':>6s} {'turn/y':>6s}")
        for spec in out:
            s = out[spec][name]
            if s.get("days", 0) < 2:
                print(f"  {spec[:28]:28s} (no data)")
                continue
            print(
                f"  {spec[:28]:28s} {s['cagr']:+7.1%} {s['vol']:6.1%} {s['sharpe']:6.2f} "
                f"{s['max_dd']:6.1%} {s['turnover_per_year']:6.1f}"
            )
    if args.factors:
        table = factors.load(args.factor_file)
        print(
            f"Fama-French 5 + momentum (Newey-West t, {factors.NW_LAGS} lags; "
            f"factors {min(table)}..{max(table)}): excess return on the factors"
        )
        for name, a, b in periods:
            print(f"== factors, {name}")
            for spec, result in results.items():
                res = factors.regress(result.dates, result.returns, table, a, b)
                out[spec][name]["factors"] = res
                print(factors.describe(spec, res))
    if args.json:
        with open(args.json, "w") as f:
            json.dump(out, f, indent=1)


def cmd_reconcile(args) -> None:
    import httpx

    day = args.date or str(datetime.now(NY).date())
    if args.executions:
        with open(args.executions) as f:
            executions = json.load(f)
    else:
        body = httpx.get(f"{args.backend}/orders/executions", timeout=30).json()
        if not body.get("success"):
            raise SystemExit(f"/orders/executions: {body.get('detail')}")
        executions = body["data"]
    executions = [
        e for e in executions if str(e.get("time", "")).startswith(day) or args.executions
    ]
    executions, left_out = scorecard.drop_excluded(executions, args.executions_dir)
    if left_out:
        print(f"{left_out} e2e test fill(s) left out ({args.executions_dir}/excluded.json)")
    real, still_open = reconcile.round_trips(executions, algo_ref(args.algo))
    pinned, universe = reconcile.pinned_overrides(args.algo, args.set)
    if pinned:
        shown = [p if len(p) < 60 else p[:57] + "..." for p in pinned]
        print(f"using the dashboard's pinned configuration: {' '.join(shown)}")
        args.set = [*(args.set or []), *pinned]
    if args.fetch is not None:
        wanted = set(filter(None, args.fetch.split(","))) | set(universe)
        symbols = sorted({t["symbol"] for t in real} | wanted)
        fetch.fetch(DataStore(args.data), args.backend, symbols, 1, say=lambda *_: None)
    args.start = args.end = day
    args.continuous = False
    overrides = _assignments(args.set, many=False)
    tasks, _ = _tasks(args, [overrides], None)
    combined = _combine(runner.run_many(tasks, 1, lambda _: None))
    for error in combined["errors"]:
        print(f"  ERROR {error}")
    rows = reconcile.match(real, combined["trades"] + combined["open"], args.match_seconds)
    print(f"{args.algo} {day}: simulated vs real (orderRef algo:{args.algo})")
    books = combined["summary"].get("books")
    if books:
        reads = books.get("served", 0) + books.get("synthetic", 0)
        print(
            f"recorded books ({args.books_dir}): {books.get('served', 0)} of {reads} depth reads"
            " served as recorded, the rest synthetic"
        )
    print(reconcile.format_report(rows, still_open))
    if args.tally:
        reconcile.record(
            args.tally,
            args.algo,
            day,
            reconcile.summarize(rows),
            len(still_open),
            " ".join(args.set or []),
        )
        trades = reconcile.trades_path(args.tally)
        market = MarketSim(DataStore(args.data), SimParams(**runner.split_overrides(overrides)[1]))

        def quote_at(symbol: str, side: str, when: datetime) -> float | None:
            q = market.quote(symbol, when.timestamp())
            return None if not q else (q[1] if side == "long" else q[0])

        reconcile.record_trades(trades, args.algo, day, rows, quote_at)
        t = reconcile.totals(args.tally, args.algo)
        print(reconcile.format_totals(t))
        print(reconcile.format_gaps(reconcile.entry_gaps(trades, args.algo)))
        print(reconcile.format_gap_parts(reconcile.entry_gap_parts(trades, args.algo)))
        exp = reconcile.EXPECTATIONS.get(args.algo)
        if exp and exp.since:
            t = reconcile.totals(args.tally, args.algo, exp.since)
        if exp and t["days"]:
            print(reconcile.format_check(args.algo, reconcile.check(t, real, exp)))
    if args.json:
        with open(args.json, "w") as f:
            json.dump(
                {"summary": reconcile.summarize(rows), "rows": rows}, f, indent=1, default=str
            )


def _account_today(backend: str, fills: list[dict], now: datetime) -> dict | None:
    """TWS's own figure for the day; the scorecard does without when the backend can't say."""
    import httpx

    try:
        pnl, summary = (
            httpx.get(f"{backend}{path}", timeout=30).json().get("data") or []
            for path in ("/account/pnl", "/account/profile")
        )
    except httpx.HTTPError, ValueError:
        return None
    return scorecard.account_today(pnl, summary, fills, now)


def cmd_scorecard(args) -> None:
    import httpx

    if args.window:
        # Saved fills only (no fetch): the last N saved days up to --date, default the latest.
        upto = args.date or scorecard.today_ny()
        days, rows = scorecard.window(args.executions_dir, upto, args.window)
        print(scorecard.format_window(days, rows))
        if args.json:
            with open(args.json, "w") as f:
                json.dump({"days": days, "rows": rows}, f, indent=1, default=str)
        return
    day = args.date or scorecard.today_ny()
    if not args.date or args.date == scorecard.today_ny():
        body = httpx.get(f"{args.backend}/orders/executions", timeout=30).json()
        if not body.get("success"):
            raise SystemExit(f"/orders/executions: {body.get('detail')}")
        saved = scorecard.save(args.executions_dir, body["data"])
        print("saved " + (", ".join(f"{d}: {n} fills" for d, n in saved.items()) or "no fills"))
        now = datetime.now(NY)
        if account := _account_today(args.backend, body["data"], now):
            scorecard.save_account(args.executions_dir, account, now)
    rows = scorecard.build(args.executions_dir, day)
    days = len(scorecard.saved_days(args.executions_dir, day))
    print(
        scorecard.format_report(day, rows, days, scorecard.load_account(args.executions_dir, day))
    )
    if args.json:
        with open(args.json, "w") as f:
            json.dump(rows, f, indent=1, default=str)


def cmd_exits(args) -> None:
    days = [d.strip() for d in args.days.split(",") if d.strip()]
    dirs = {"five_sec_dir": args.five_sec_dir, "minute_dir": args.minute_dir}
    if args.action == "fetch":
        if args.dry:
            reqs = exits.fetch_requests(exits.fetch_windows(days, args.logs_dir))
            print(f"{len(reqs)} requests (~{len(reqs) * 11 / 60:.0f} min)")
            return
        exits.fetch(days, args.backend, args.five_sec_dir, args.logs_dir)
        return
    ladder = exits.Ladder.parse(args.ladder) if args.ladder else exits.Ladder()
    base = args.baseline and (exits.X5 if args.baseline.lower() == "x5" else args.baseline)
    res = exits.compare(
        days, ladder, args.logs_dir, baseline=exits.Ladder.parse(base) if base else None, **dirs
    )
    print(exits.format_report(days, ladder, res))
    if args.json:
        with open(args.json, "w") as f:
            json.dump(res, f, indent=1, default=str)


def cmd_calibrate(args) -> None:
    _, sim, _ = runner.split_overrides(_assignments(args.set, many=False))
    fixed = SimParams(**sim)
    result = calibrate.compare(
        args.book,
        args.data,
        date.fromisoformat(args.start) if args.start else date.min,
        date.fromisoformat(args.end) if args.end else date.max,
        fixed,
        args.min_reads,
    )
    print(calibrate.format_report(result))
    if args.json:
        with open(args.json, "w") as f:
            json.dump(result, f, indent=1, default=str)


def cmd_spreads(args) -> None:
    _, sim, _ = runner.split_overrides(_assignments(args.set, many=False))

    def days(text):
        return [date.fromisoformat(d) for d in text.split(",")] if text else None

    sim_days = days(args.sim_days)
    if args.same_days:
        sim_days = days(args.days) or sorted({d for d, _ in quotes.recorded(args.quotes)})
    result = quotes.compare(args.quotes, args.data, days(args.days), sim_days, SimParams(**sim))
    print(quotes.format_report(result))
    if args.json:
        with open(args.json, "w") as f:
            json.dump(result, f, indent=1, default=str)


def cmd_outages(args) -> None:
    from pathlib import Path

    from backtest.recordings import ib_events

    root = Path(args.dir) if args.dir else ib_events.DIR
    day_list = args.days or [d for d in [ib_events.latest_day(root)] if d]
    if not day_list:
        sys.exit(f"no connection history in {root}")
    print(ib_events.report(day_list, root, now=wall.time()))


def cmd_fundamentals(args) -> None:
    from backtest.sources import fundamentals

    try:
        fundamentals.update(os.environ.get("SEC_USER_AGENT", ""), force=args.force)
    except (fundamentals.Refused, fundamentals.httpx.HTTPError) as e:
        sys.exit(f"company figures: {type(e).__name__}: {e}; the table is as it was")


def cmd_short_interest(args) -> None:
    from backtest.sources import short_interest

    try:
        short_interest.update()
    except (ValueError, short_interest.httpx.HTTPError) as e:
        sys.exit(f"short interest: {type(e).__name__}: {e}; the counts before it are saved")


def cmd_earnings(args) -> None:
    from backtest.sources import earnings

    try:
        earnings.record(args.backend)
    except (earnings.Unanswered, earnings.httpx.HTTPError) as e:
        sys.exit(f"earnings calendar: {type(e).__name__}: {e}; nothing saved")


def cmd_memory(args) -> None:
    from pathlib import Path

    from backtest.recordings import sysmem

    root = Path(args.dir) if args.dir else sysmem.DIR
    day_list = args.days or sysmem.days(root)[-1:]
    if not day_list:
        sys.exit(f"no memory samples in {root} (start the Memory Recorder)")
    print("\n\n".join(sysmem.report(d, root, at=args.at, top=args.top) for d in day_list))


def cmd_tickcheck(args) -> None:
    from backtest.recordings import tickcheck

    root = args.dir or tickcheck.T.TICK_DIR
    day_list = args.days or tickcheck.days(root)[-1:]
    syms = args.symbols.split(",") if args.symbols else None
    text, ok = tickcheck.report(day_list, root, syms)
    print(text)
    if not ok:
        sys.exit(1)


def cmd_tickfeatures(args) -> None:
    from backtest.recordings import tickcheck, tickfeatures

    root = args.dir or tickfeatures.T.TICK_DIR
    day = args.day or tickcheck.days(root)[-1]
    syms = args.symbols.split(",") if args.symbols else tickcheck.symbols_on(day, root)
    print(tickfeatures.run(day, syms, args.out, root))


def cmd_fees(args) -> None:
    from backtest.performance import fees

    print(fees.main(args.day, args.plan, args.dir or fees.EXECUTIONS_DIR))


def cmd_execq(args) -> None:
    from backtest.performance import execq

    bars = args.bars.split(",") if args.bars else None
    print(execq.main(args.days, args.dir or execq.EXECUTIONS_DIR, bars))


def cmd_markout(args) -> None:
    from backtest.performance import markout

    days = [d.strip() for d in (args.days or "").split(",") if d.strip()]
    data = args.data or markout.DATA_DIR
    folder = args.dir or os.path.join(data, "executions")
    if args.action == "fetch":
        days = days or markout.saved_days(folder)[-1:]
        markout.fetch(days, args.backend, folder, data, dry=args.dry)
        return
    print(markout.main(days, folder, data))


def cmd_data(args):
    from . import BACKEND_DIR, datasets

    if args.parquet:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from . import DATA_DIR, columnar

        today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        done = columnar.convert_finished(DATA_DIR, today, dry_run=args.dry_run)
        print(
            f"{done['pending']} finished CSVs; converted {done['converted']} ({done['rows']} rows);"
            f" left as CSV (not a table) {len(done['refused'])}; failed {len(done['failed'])}"
            + (f"; STOPPED: {done['stopped']}" if done["stopped"] else "")
        )
        if done["failed"] or done["stopped"]:
            raise SystemExit(1)
        return
    if args.plan:
        for src, dst in datasets.backup_plan(BACKEND_DIR, not args.no_sensitive):
            print(f"{src} -> {dst}")
        return
    if args.sync:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from . import offsite

        today = datetime.now(ZoneInfo("America/New_York")).date()
        ok, lines = offsite.run(today, args.dry_run, not args.no_sensitive)
        print("\n".join(lines))
        if not ok:
            raise SystemExit(1)
        return
    text, unknown = datasets.report(BACKEND_DIR)
    print(text)
    if unknown:
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m backtest", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p, algo: bool) -> None:
        p.add_argument("--data", default=DATA_DIR, help="data folder (default backtest/data)")
        if not algo:
            return
        p.add_argument("algo", choices=sorted(runner.ALGOS))
        p.add_argument(
            "--news-dir",
            default=news.NEWS_DIR,
            help="headline archive (default backtest/data/news)",
        )
        p.add_argument(
            "--scans-dir",
            default=scans.SCAN_DIR,
            help="recorded scans served as /watchlist/scan/{code} (default backtest/data/scans)",
        )
        p.add_argument(
            "--books-dir",
            help="recorded books served as /market/depth where one is at most 2 s old, else the"
            " synthetic book (e.g. backtest/data/book_ttr: the books top trade rate read)",
        )
        p.add_argument("--from", dest="start", help="first day, YYYY-MM-DD (default: all data)")
        p.add_argument("--to", dest="end", help="last day, YYYY-MM-DD")
        p.add_argument(
            "--hours",
            default="09:25-16:05",
            help="simulated hours per day (New York); a continuous run uses only the first "
            "day's start and the last day's end, and trades whenever the data has bars",
        )
        p.add_argument("--continuous", action="store_true", help="one run across all days")
        p.add_argument("--set", action="append", metavar="NAME=VALUE", help="override (repeatable)")
        p.add_argument(
            "--jobs",
            type=int,
            default=os.cpu_count() or 1,
            help="most worker processes at once (fewer while free memory is short)",
        )
        p.add_argument("--out", help="results folder (default backtest/results/<run>)")

    p = sub.add_parser("run", help="one backtest")
    common(p, algo=True)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("sweep", help="a grid of parameter values")
    common(p, algo=True)
    p.add_argument("--grid", action="append", metavar="NAME=V1,V2", help="values to try")
    p.set_defaults(func=cmd_sweep)

    p = sub.add_parser("fetch", help="pull bars from the running backend")
    common(p, algo=False)
    p.add_argument("--symbols", help="comma-separated symbols")
    p.add_argument("--scanner", action="store_true", help="add (and save) today's scanner lists")
    p.add_argument(
        "--days",
        type=int,
        help="trading days of 1-minute bars (default 20; 5 with --scans; 0 = none, e.g. with --daily)",
    )
    p.add_argument(
        "--end",
        metavar="YYYY-MM-DD",
        help="the 1-minute walk ends on this day instead of now (resume a stopped fetch)",
    )
    p.add_argument("--ext", action="store_true", help="include extended-hours bars")
    p.add_argument(
        "--quotes",
        action="store_true",
        help="also fetch the minutes' real bid/ask bars: the simulator then quotes their spread",
    )
    p.add_argument(
        "--update",
        action="store_true",
        help="up to 5 days: ask IB only from the last day already held (same bars as without it, less to load)",
    )
    p.add_argument("--daily", metavar="DURATION", help='also fetch daily bars, e.g. "2 Y"')
    p.add_argument(
        "--adjusted",
        action="store_true",
        help="daily bars adjusted for dividends (total return); use a separate --data folder",
    )
    p.add_argument(
        "--index",
        metavar="SYMBOLS",
        help="comma-separated indexes (e.g. VIX,VIX3M,VIX9D): daily bars only, needs --daily",
    )
    p.add_argument("--index-exchange", default="CBOE", help="exchange of the --index symbols")
    p.add_argument(
        "--news",
        metavar="SYMBOLS",
        help="comma-separated symbols whose headlines to add to the news archive (IB keeps "
        "~6 months of Dow Jones; run it at least monthly)",
    )
    p.add_argument("--news-dir", default=news.NEWS_DIR, help="(default backtest/data/news)")
    p.add_argument(
        "--scans",
        metavar="DAY,...",
        help="fetch bars for every name the Scan Recorder saved on these days, ending that day",
    )
    p.add_argument("--scans-dir", default=scans.SCAN_DIR, help="(default backtest/data/scans)")
    p.add_argument(
        "--scan-codes",
        metavar="CODE,...",
        help="with --scans: only these scans' names (default all; TOP_TRADE_RATE alone lists "
        "hundreds a day)",
    )
    p.add_argument(
        "--news-providers", default="", help="'+'-joined provider codes (default: all subscribed)"
    )
    p.add_argument(
        "--futures",
        metavar="ROOTS",
        help="comma-separated futures markets (e.g. MES,MGC,10Y; /futures/markets lists them): "
        "every contract's daily bars IB still has, expired ones included, and each market's "
        "stitched back-adjusted series",
    )
    p.add_argument(
        "--futures-dir", default=futures_data.FUTURES_DIR, help="(default backtest/data/futures)"
    )
    p.add_argument("--backend", default=os.environ.get("BACKEND_URL", "http://localhost:8000"))
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("edge", help="measure the book's edge from recordings")
    common(p, algo=False)
    p.add_argument("--book", default=BOOK_DIR, help="recordings (default backtest/data/book)")
    p.add_argument("--from", dest="start", help="first day, YYYY-MM-DD")
    p.add_argument("--to", dest="end", help="last day, YYYY-MM-DD")
    p.add_argument("--horizon", type=int, default=60, help="sim.edge_horizon to calibrate at")
    p.add_argument("--enter", type=float, default=0.6, help="ENTER_IMBALANCE of the signal")
    p.add_argument("--last-min", type=float, default=0.45, help="ENTER_LAST_MIN of the signal")
    p.add_argument("--json", metavar="FILE", help="also write the numbers as JSON")
    p.set_defaults(func=cmd_edge)

    p = sub.add_parser("daily", help="a daily-close portfolio strategy vs baselines")
    p.add_argument(
        "strategy",
        help=f"{', '.join(daily_strategies.STRATEGIES)}, hold:SYM or mix:SYM=W,SYM=W",
    )
    p.add_argument("--data", default=DATA_DIR, help="data folder with adjusted 1day bars")
    p.add_argument("--from", dest="start", help="first day, YYYY-MM-DD")
    p.add_argument("--to", dest="end", help="last day, YYYY-MM-DD")
    p.add_argument("--split", help="also report before / after this date (tune / judge)")
    p.add_argument("--schedule", choices=daily.SCHEDULES, default="monthly")
    p.add_argument("--set", action="append", metavar="NAME=VALUE", help="strategy parameter")
    p.add_argument(
        "--vs", action="append", help="baseline spec (default hold:SPY and mix:SPY=0.6,AGG=0.4)"
    )
    p.add_argument("--cost-bps", type=float, default=5.0, help="cost per unit of traded weight")
    p.add_argument("--cash", default="BIL", help="what idle weight earns ('' for nothing)")
    p.add_argument("--json", help="also write the stats as JSON")
    p.add_argument(
        "--factors",
        action="store_true",
        help="also regress each strategy's daily excess return on the Fama-French 5 factors + momentum",
    )
    p.add_argument("--factor-file", default=factors.FACTOR_FILE, help="factor table (ff_factors)")
    p.add_argument(
        "--universe",
        help="point-in-time membership CSV (date,tickers), e.g. backtest/data/sp500/components.csv: "
        "ctx.members and the ew:members baseline",
    )
    p.add_argument(
        "--drop-suspect",
        action="store_true",
        help="blank bars that move above x2 or below x0.4 in a day (members only with --universe), and "
        "leave out members that trade too little to be one (a reused ticker's other company)",
    )
    p.set_defaults(func=cmd_daily)
    p = sub.add_parser("reconcile", help="today's simulated trades vs the algo's real fills")
    p.add_argument("algo", choices=sorted(runner.ALGOS))
    p.add_argument("--date", help="day, YYYY-MM-DD (default today; IB keeps today's fills only)")
    p.add_argument("--data", default=DATA_DIR, help="data folder with that day's 1-minute bars")
    p.add_argument(
        "--set",
        action="append",
        metavar="NAME=VALUE",
        help="the overrides it ran with (the algo's pinned run_env is added unless set here)",
    )
    p.add_argument("--hours", default="09:25-16:05", help="simulated hours (New York)")
    p.add_argument(
        "--fetch",
        nargs="?",
        const="",
        metavar="SYMBOLS",
        help="first fetch today's bars for the traded symbols and the pinned universe "
        "(run_env *_SYMBOLS), plus these",
    )
    p.add_argument("--executions", help="read executions from this JSON file instead")
    p.add_argument(
        "--tally",
        default=os.path.join(RESULTS_DIR, "reconcile_tally.csv"),
        help="running tally to record the day in (default backtest/results/reconcile_tally.csv; "
        "'' = don't record)",
    )
    p.add_argument("--match-seconds", type=float, default=reconcile.MATCH_SECONDS)
    p.add_argument(
        "--executions-dir",
        default=scorecard.EXECUTIONS_DIR,
        help="folder whose excluded.json lists the e2e test fills to leave out",
    )
    p.add_argument(
        "--scans-dir",
        default=scans.SCAN_DIR,
        help="recorded scans served as /watchlist/scan/{code} (default backtest/data/scans)",
    )
    p.add_argument(
        "--books-dir",
        help="recorded books served as /market/depth where one is at most 2 s old, else the"
        " synthetic book (e.g. backtest/data/book_ttr: the books top trade rate read)",
    )
    p.add_argument("--json", help="also write the rows as JSON")
    p.add_argument("--backend", default=os.environ.get("BACKEND_URL", "http://localhost:8000"))
    p.set_defaults(func=cmd_reconcile)

    p = sub.add_parser(
        "scorecard", help="save today's fills; every algo's real trades vs its expectation"
    )
    p.add_argument("--date", help="a saved day, YYYY-MM-DD (default today, fetched from IB)")
    p.add_argument(
        "--window",
        type=int,
        help="each algo over the last N saved days up to --date (saved fills only, nothing fetched):"
        " trades, net, fees, net at Tiered, net per trade, positive days, worst day",
    )
    p.add_argument("--executions-dir", default=scorecard.EXECUTIONS_DIR)
    p.add_argument("--json", help="also write the rows as JSON")
    p.add_argument("--backend", default=os.environ.get("BACKEND_URL", "http://localhost:8000"))
    p.set_defaults(func=cmd_scorecard)

    p = sub.add_parser(
        "exits", help="top_trade_rate exits on 5-second bars: fetch, or replay vs the real exits"
    )
    p.add_argument("action", choices=("fetch", "replay"))
    p.add_argument("--days", required=True, help="YYYY-MM-DD[,...] (journal days)")
    p.add_argument(
        "--ladder", help="challenger exit, e.g. be=0.05,lock=0.5:0.25,trail=1.5,w=0.5 (replay)"
    )
    p.add_argument(
        "--baseline",
        help="exit the challenger is judged against (replay): a ladder, or x5 = the shipped ladder"
        " from 2026-12-16; default the pre-ladder exit",
    )
    p.add_argument("--five-sec-dir", default=exits.FIVE_SEC_DIR)
    p.add_argument("--minute-dir", default=exits.MINUTE_DIR, help="1-min fallback (ttr_dyn)")
    p.add_argument("--logs-dir", default=exits.LOGS_DIR, help="journal + run logs (read only)")
    p.add_argument("--dry", action="store_true", help="fetch: only count the requests")
    p.add_argument("--json", metavar="FILE", help="replay: also write the numbers as JSON")
    p.add_argument("--backend", default=os.environ.get("BACKEND_URL", "http://localhost:8000"))
    p.set_defaults(func=cmd_exits)

    p = sub.add_parser("calibrate", help="simulated vs recorded books")
    common(p, algo=False)
    p.add_argument("--book", default=BOOK_DIR, help="recordings (default backtest/data/book)")
    p.add_argument("--from", dest="start", help="first day, YYYY-MM-DD")
    p.add_argument("--to", dest="end", help="last day, YYYY-MM-DD")
    p.add_argument("--set", action="append", metavar="sim.NAME=VALUE", help="try a sim parameter")
    p.add_argument(
        "--min-reads",
        type=int,
        default=calibrate.MIN_READS,
        help="smallest symbol-day compared (default 200; ~60 for top trade rate's own books, book_ttr)",
    )
    p.add_argument("--json", metavar="FILE", help="also write the numbers as JSON")
    p.set_defaults(func=cmd_calibrate)

    p = sub.add_parser("spreads", help="simulated vs recorded quoted spreads, by session")
    common(p, algo=False)
    p.add_argument(
        "--quotes", default=quotes.QUOTE_DIR, help="recordings (default backtest/data/quotes)"
    )
    p.add_argument("--days", help="recorded days to use, YYYY-MM-DD,... (default all)")
    p.add_argument("--sim-days", help="bar days to simulate, YYYY-MM-DD,... (default all)")
    p.add_argument(
        "--same-days",
        action="store_true",
        help="simulate only the recorded days (fetch their bars first)",
    )
    p.add_argument("--set", action="append", metavar="sim.NAME=VALUE", help="try a sim parameter")
    p.add_argument("--json", metavar="FILE", help="also write the numbers as JSON")
    p.set_defaults(func=cmd_spreads)

    p = sub.add_parser("gen", help="generate made-up bars")
    common(p, algo=False)
    p.add_argument("--symbols", required=True)
    p.add_argument("--days", type=int, default=5)
    p.add_argument("--end", help="last day, YYYY-MM-DD (default yesterday)")
    p.add_argument("--seed", type=int, default=1)
    p.set_defaults(func=cmd_gen)

    p = sub.add_parser("data", help="the data catalogue: tiers, sizes, what to back up")
    p.add_argument("--plan", action="store_true", help="list what a backup would upload")
    p.add_argument(
        "--no-sensitive",
        action="store_true",
        help="with --plan / --sync: leave out fills and trade books (account data)",
    )
    p.add_argument(
        "--sync",
        action="store_true",
        help="copy the finished days of the recordings to S3 (TICK_S3_BUCKET, AWS_PROFILE, AWS_REGION in .env)",
    )
    p.add_argument(
        "--dry-run", action="store_true", help="with --sync / --parquet: show, don't change"
    )
    p.add_argument(
        "--parquet",
        action="store_true",
        help="convert every finished data CSV to Parquet (checked value by value, then the CSV removed;"
        " today's recordings and tick days are left)",
    )
    p.set_defaults(func=cmd_data)

    p = sub.add_parser("tickcheck", help="data quality of recorded tick days (before a judge)")
    p.add_argument("days", nargs="*", help="YYYY-MM-DD (default: the latest recorded day)")
    p.add_argument("--dir", help="tick folder (default backtest/data/ticks)")
    p.add_argument("--symbols", help="comma-separated (default: every symbol of the day)")
    p.set_defaults(func=cmd_tickcheck)

    p = sub.add_parser("tickfeatures", help="per-second features + forward returns of a tick day")
    p.add_argument("day", nargs="?", help="YYYY-MM-DD (default: the latest recorded day)")
    p.add_argument("--out", required=True, help="folder for <DAY>_<SYMBOL>.csv")
    p.add_argument("--dir", help="tick folder (default backtest/data/ticks)")
    p.add_argument("--symbols", help="comma-separated (default: every symbol of the day)")
    p.set_defaults(func=cmd_tickfeatures)

    p = sub.add_parser("fees", help="IB's charged commissions vs the fee model, per order")
    p.add_argument("day", nargs="?", help="YYYY-MM-DD (default: the latest saved day)")
    p.add_argument("--plan", choices=("fixed", "tiered"), help="default: IB_PRICING")
    p.add_argument("--dir", help="executions folder (default backtest/data/executions)")
    p.set_defaults(func=cmd_fees)

    p = sub.add_parser("execq", help="each order's fills vs the arrival mid it was sent into")
    p.add_argument("days", nargs="*", help="YYYY-MM-DD ... (default: the latest saved day)")
    p.add_argument("--dir", help="executions folder (default backtest/data/executions)")
    p.add_argument(
        "--bars",
        help="data folders for the short sales' SSR state, comma-separated "
        "(default backtest/data/scans_bars,backtest/data/ttr_dyn)",
    )
    p.set_defaults(func=cmd_execq)

    p = sub.add_parser(
        "markout", help="where the mid went 5 s .. 15 min after each real order filled (bp)"
    )
    p.add_argument("action", nargs="?", default="report", choices=("report", "fetch"))
    p.add_argument("--days", help="YYYY-MM-DD[,...] saved days (default: the latest)")
    p.add_argument(
        "--data", help="data root (default backtest/data): markout_5s/, ttr_5s/, executions/"
    )
    p.add_argument("--dir", help="executions folder (default DATA/executions)")
    p.add_argument("--dry", action="store_true", help="fetch: only count the requests")
    p.add_argument("--backend", default=os.environ.get("BACKEND_URL", "http://localhost:8000"))
    p.set_defaults(func=cmd_markout)

    p = sub.add_parser("outages", help="when the backend had no IB connection, per day")
    p.add_argument("days", nargs="*", help="YYYY-MM-DD ... (default: the latest recorded day)")
    p.add_argument("--dir", help="events folder (default backtest/data/ib_events)")
    p.set_defaults(func=cmd_outages)

    p = sub.add_parser("fundamentals", help="company figures from the SEC (once a day is enough)")
    p.add_argument("--force", action="store_true", help="build even if the SEC's file is unchanged")
    p.set_defaults(func=cmd_fundamentals)

    p = sub.add_parser("short-interest", help="shares sold short, twice a month (FINRA)")
    p.set_defaults(func=cmd_short_interest)

    p = sub.add_parser("earnings", help="who reports when, from IB's scanner (saves today's view)")
    p.add_argument("--backend", default="http://localhost:8000")
    p.set_defaults(func=cmd_earnings)

    p = sub.add_parser("memory", help="what held the machine's memory (Memory Recorder)")
    p.add_argument("days", nargs="*", help="YYYY-MM-DD ... (default: the latest recorded day)")
    p.add_argument("--at", help="HH:MM[:SS]: the sample nearest this time (default: the tightest)")
    p.add_argument("--top", type=int, default=12, help="processes to list (default 12)")
    p.add_argument("--dir", help="samples folder (default backtest/data/sysmem)")
    p.set_defaults(func=cmd_memory)

    p = sub.add_parser(
        "splits", help="later splits in a folder's bars, found in their volumes (splits.json)"
    )
    common(p, algo=False)
    p.add_argument("--symbols", help="comma-separated (default: every symbol of the folder)")
    p.add_argument(
        "--write",
        action="store_true",
        help="add what splits.json lacks (its own rows are never changed)",
    )
    p.set_defaults(func=cmd_splits)

    p = sub.add_parser("info", help="what the data folder holds")
    common(p, algo=False)
    p.set_defaults(func=cmd_info)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
