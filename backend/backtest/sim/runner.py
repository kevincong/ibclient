"""Run an algo against the simulated backend.

``run_window`` runs one stretch of simulated time in this process;
``run_many`` fans windows (one per trading day, or one continuous range) and
parameter sets out to worker processes. Each worker is a fresh interpreter,
so algo module state never leaks between runs.

Overrides (``--set`` / ``--grid``) come in three kinds:

    NAME=value        an algo module constant, e.g. STOP_VOL_MULT=2.0
    sim.NAME=value    a simulation parameter (synth.SimParams), e.g. sim.edge=0.2
    env.NAME=value    an environment variable read when the algo module is
                      imported, e.g. env.TTR_SESSIONS=RTH,EXT; env.IB_PRICING=tiered
                      is the plan the algo's own cost logic assumes (fee gates,
                      break-even stops) and, without sim.fee_plan, the simulated bill
"""

import asyncio
import contextlib
import csv
import difflib
import importlib
import multiprocessing
import os
import random
import shutil
import sys
import tempfile
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import asdict
from datetime import date, datetime, time
from pathlib import Path

from app.core import clock, paths
from app.core.market_calendar import NY, is_trading_day
from app.core.orders import costs
from app.core.private_algos import REGISTRY as PRIVATE
from app.core.private_algos import Registry
from backtest.bars import DataStore
from backtest.book import RecordedBooks
from backtest.recordings.scans import SCAN_DIR, SimScans
from backtest.sim import vclock, workers
from backtest.sim.broker import SimBroker, trip_row
from backtest.sim.server import SimBackend
from backtest.sim.synth import MarketSim, SimParams
from backtest.sources.news import NEWS_DIR, SimNews

# key -> (module, class, or the function that makes the algo). Options have no simulated data; news comes from the
# headline archive (backtest/sources/news.py).
ALGOS = {
    "top_trade_rate": ("top_trade_rate_algo", "make_algo"),
    "orb": ("opening_range_breakout_algo", "OpeningRangeBreakoutAlgo"),
    "vwap_reversion": ("vwap_breakout_algo", "VwapReversionAlgo"),
    "gap_continuation": ("gap_continuation_algo", "GapContinuationAlgo"),
    "order_flow_imbalance": ("turn_day_algo", "make_algo"),
    "soxl_soxs": ("soxl_after_fall_algo", "SoxlSoxsMomentumAlgo"),
    "etf_dual_momentum": ("etf_dual_momentum_algo", "EtfDualMomentumAlgo"),
    "pairs_stat_arb": ("pairs_stat_arb_algo", "PairsStatArbAlgo"),
    "rsi_pullback": ("rsi_pullback_algo", "RsiPullbackAlgo"),
    "month_end_treasury": ("month_end_treasury_algo", "MonthEndTreasuryAlgo"),
    "low_close_rebound": ("low_close_rebound_algo", "LowCloseReboundAlgo"),
    "news_sentiment": ("news_algo", "make_algo"),
}
# Algos that hold positions overnight: one continuous run, not a run per day.
# news_sentiment too: it holds across sessions, and a restart each morning
# would baseline the night's headlines as already seen.
MULTI_DAY = {
    "etf_dual_momentum",
    "low_close_rebound",
    "month_end_treasury",
    "news_sentiment",
    "pairs_stat_arb",
    "rsi_pullback",
    "soxl_soxs",
}


def _with_private(private: Registry) -> tuple[dict, set[str]]:
    """``ALGOS`` and ``MULTI_DAY`` with the private algos' own classes: an entry with a ``"class"`` and a
    ``"backtest": {"multi_day": true | false}``."""
    shipped = [{"key": k, "runs": v, "multi_day": k in MULTI_DAY} for k, v in ALGOS.items()]
    entries = [
        {
            "key": e["key"],
            "runs": (Path(e["script"]).stem, e["class"])
            if "backtest" in e and e.get("class")
            else None,
            "multi_day": e.get("backtest", {}).get("multi_day", False),
        }
        for e in private.entries
    ]
    merged = [a for a in Registry(entries, private.only).merge(shipped) if a["runs"]]
    return {a["key"]: a["runs"] for a in merged}, {a["key"] for a in merged if a["multi_day"]}


ALGOS, MULTI_DAY = _with_private(PRIVATE)
if paths.PRIVATE_ALGOS and PRIVATE.entries:
    sys.path.append(str(paths.PRIVATE_ALGOS))


def split_overrides(overrides: dict) -> tuple[dict, dict, dict]:
    """(module constants, sim parameters, environment variables)."""
    module, sim, env = {}, {}, {}
    for name, value in overrides.items():
        if name.startswith("sim."):
            sim[name[4:]] = value
        elif name.startswith("env."):
            env[name[4:]] = str(value)
        else:
            module[name] = value
    unknown = set(sim) - SimParams.names()
    if unknown:
        raise ValueError(f"unknown simulation parameter(s): {', '.join(sorted(unknown))}")
    return module, sim, env


def settings(overrides: dict, data_dir: str, books_dir: str | None, scans_dir: str | None) -> dict:
    """What a run's result depends on beyond the algo's own constants, recorded with it: every
    simulation parameter as it ran (defaults included, so a later change of a default doesn't make an
    old summary read differently), the commission plan the simulator billed and the one the algo's
    cost logic assumed, and where spreads, books and scanner lists came from."""
    _constants, sim, env = split_overrides(overrides)
    params = SimParams(**sim)
    algo_plan = env.get("IB_PRICING", "").strip().lower() or costs.PLAN
    billed = params.fee_plan or algo_plan
    store = DataStore(data_dir)
    return {
        "sim": asdict(params),
        "fees": {
            "billed": billed,
            "algo_assumes": algo_plan,
            "liquidity": "every fill taking" if billed == "tiered" else "n/a (fixed)",
        },
        "spreads": {
            "symbols": len(store.symbols("1min")),
            "with_real_quotes": len(store.symbols("1min_bidask")),
            "else": "modelled (synth.py)",
        },
        "books": books_dir or "synthetic (sim.edge)",
        "scans": scans_dir or SCAN_DIR,
        "data": data_dir,
    }


def run_window(task: dict) -> dict:
    """One backtest. ``task``: ``algo``, ``data_dir``, ``start`` / ``end``
    (epoch seconds), ``overrides`` and optionally ``out_dir`` (keeps the
    algo's log there) and ``verbose`` (echo the algo's log)."""
    from utils import run_logger, runtime  # the algos' own modules (backend/algo)

    module_name, class_name = ALGOS[task["algo"]]
    constants, sim, env = split_overrides(task.get("overrides") or {})
    params = SimParams(**sim)
    books = RecordedBooks(task["books_dir"]) if task.get("books_dir") else None
    market = MarketSim(DataStore(task["data_dir"]), params, books)
    broker = SimBroker(market, params)
    backend = SimBackend(
        market,
        broker,
        SimNews(task.get("news_dir") or NEWS_DIR, params.news_delay),
        SimScans(task.get("scans_dir") or SCAN_DIR),
    )

    # The algo's state files (ownership ledger, open trades, journal) go to a
    # fresh folder per run: state left by an earlier run would be adopted.
    out_dir = task.get("out_dir")
    log_dir = tempfile.mkdtemp(prefix="backtest-")
    log_file = None
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        log_file = open(os.path.join(out_dir, "algo.log"), "w")  # noqa: SIM115

    saved_env = {k: os.environ.get(k) for k in env}
    saved_plan = costs.PLAN
    saved: dict = {}
    # The algos write ledgers, journals and logs under run_logger.LOG_DIR:
    # never the real backend/algo/logs, which a live algo would adopt from.
    saved_logger = (run_logger.LOG_DIR, run_logger.write_line)
    run_logger.LOG_DIR = log_dir
    run_logger.write_line = lambda prefix, line: log_file and log_file.write(line + "\n")
    error, starts = None, 0

    async def main(module) -> None:
        nonlocal error, starts
        rng = random.Random(f"{params.seed}:restarts")
        stops = (rng.uniform(task["start"], task["end"]) for _ in range(params.restarts))
        for until in [*sorted(stops), task["end"]]:
            algo = getattr(module, class_name)()
            await algo.backend.http.aclose()
            algo.backend.http = backend.client()
            starts += 1
            running = asyncio.create_task(algo.run())
            await asyncio.wait({running}, timeout=until - clock.time())
            if until < task["end"]:
                await runtime.finish_orders(algo, lambda line: None)  # as its process stops
            if running.done() and not running.cancelled() and running.exception():
                error = repr(running.exception())
            running.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await running
            await algo.close()
        broker.advance(task["end"])

    try:
        os.environ.update(env)
        if "IB_PRICING" in env:
            # costs.PLAN is read once, when app.core.orders.costs is first imported (by the simulator,
            # before this run's env is set): set it here, or env.IB_PRICING never reaches the
            # algo's fee gate and break-even stops (nor the simulated bill without sim.fee_plan).
            costs.PLAN = costs._plan()
        reload = bool(env) and module_name in sys.modules
        module = importlib.import_module(module_name)
        if reload:
            module = importlib.reload(module)
        if task["algo"] in {e["key"] for e in PRIVATE.entries}:
            source = Path(module.__file__).read_text()
            if unread := [n for n in env if n != "IB_PRICING" and n not in source]:
                raise ValueError(
                    f"{module_name} doesn't read {', '.join(unread)}: a private algo's settings are its "
                    "constants (NAME=value); PRIVATE_ALGOS= runs the shipped algo"
                )
        for name in constants:
            if not hasattr(module, name):
                close = difflib.get_close_matches(name, [n for n in dir(module) if n.isupper()], 3)
                hint = f" (did you mean {', '.join(close)}?)" if close else ""
                raise ValueError(f"{module_name} has no constant {name}{hint}")
        if hasattr(module, "RECORD_BOOKS"):  # never simulated books in the recordings
            constants = constants | {"RECORD_BOOKS": False}
        if hasattr(module, "SHADOW_RANK"):  # a log for live days: here it only costs requests
            constants = constants | {"SHADOW_RANK": False}
        saved = {name: getattr(module, name) for name in constants}
        for name, value in constants.items():
            setattr(module, name, value)
        quiet = contextlib.nullcontext() if task.get("verbose") else _silenced()
        with quiet:
            vclock.run(main(module), task["start"])
        journal = _read_journals(log_dir)
    finally:
        costs.PLAN = saved_plan
        for name, value in saved.items():
            setattr(module, name, value)
        run_logger.LOG_DIR, run_logger.write_line = saved_logger
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        if log_file:
            log_file.close()
        shutil.rmtree(log_dir, ignore_errors=True)

    return {
        "label": task.get("label"),
        "combo": task.get("combo", 0),
        "trades": [trip_row(t) for t in broker.trips],
        "open": [trip_row(t, unrealized) for t, unrealized in broker.open_trips(task["end"])],
        "working": [(o.symbol, o.quantity - o.filled) for o in broker.live.values()],
        "executions": len(broker.executions),
        "requests": backend.requests,
        "failed": backend.failed,
        "starts": starts,
        "screener": backend.screener,
        "books": {"served": books.served, "synthetic": books.synthetic} if books else {},
        "journal": journal,
        "error": error,
    }


@contextlib.contextmanager
def _silenced():
    with open(os.devnull, "w") as null, contextlib.redirect_stdout(null):
        yield


def _read_journals(log_dir: str) -> list[dict]:
    """Rows of the trade journal(s) the algo wrote during the run."""
    rows = []
    for name in sorted(os.listdir(log_dir)):
        if name.endswith("_journal.csv"):
            with open(os.path.join(log_dir, name), newline="") as f:
                rows.extend(csv.DictReader(f))
    return rows


def _worker(task: dict) -> dict:
    try:
        return run_window(task)
    except Exception as e:  # report it against its window instead of killing the pool
        return {
            "label": task.get("label"),
            "combo": task.get("combo", 0),
            "trades": [],
            "open": [],
            "executions": 0,
            "requests": 0,
            "journal": [],
            "error": repr(e),
        }


CONTINUOUS_HOURS_NOTE = (
    "note: continuous run: --hours {hours} sets only the first day's start and the last "
    "day's end. In between the algo trades whenever the data has bars: extended hours "
    "too if they were fetched with --ext. For regular hours only, use RTH-only bars."
)


def windows(
    store: DataStore,
    start: date,
    end: date,
    hours: tuple[time, time],
    continuous: bool,
) -> list[tuple[str, float, float]]:
    """(label, start epoch, end epoch) per trading day with bars in
    [start, end], or one window across them all (``continuous``: from the
    first day's ``hours[0]`` to the last day's ``hours[1]``, nights included,
    so ``hours`` doesn't confine the days in between)."""
    days = [d for d in store.days() if start <= d <= end and is_trading_day(d)]
    if not days:
        return []

    def at(day: date, clock_time: time) -> float:
        return datetime.combine(day, clock_time, NY).timestamp()

    if continuous:
        return [(f"{days[0]}..{days[-1]}", at(days[0], hours[0]), at(days[-1], hours[1]))]
    return [(str(d), at(d, hours[0]), at(d, hours[1])) for d in days]


def _measured(task: dict) -> tuple[dict, float]:
    """A worker's result and its peak memory (one task per process: the task's own)."""
    result = _worker(task)
    return result, workers.peak_rss_mb()


WAIT_SECONDS = 2.0  # re-read free memory this often while workers run


def run_many(
    tasks: list[dict],
    jobs: int,
    progress=None,
    *,
    fn=_measured,
    meter=workers.read_memory,
    say=lambda text: print(text, file=sys.stderr, flush=True),
) -> list[dict]:
    """Run tasks in worker processes (a fresh interpreter each), results in task order.

    ``jobs`` is the most at once; how many actually run is decided from free memory as
    workers finish (``backtest/sim/workers.py``), so a sweep can't take the machine's memory."""
    if not tasks:
        return []
    cap = workers.WorkerCap(jobs=min(jobs, len(tasks)))
    results: list[dict | None] = [None] * len(tasks)
    pending = list(enumerate(tasks))
    running: dict = {}  # future -> task index
    shown = None
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(
        max_workers=max(1, min(jobs, len(tasks))), mp_context=context, max_tasks_per_child=1
    ) as pool:
        while pending or running:
            target = cap.decide(len(running), meter())
            if target != shown and pending:
                say(f"workers: {target} at once ({cap.last_reason})")
                shown = target
            while pending and len(running) < target:
                i, task = pending.pop(0)
                running[pool.submit(fn, task)] = i
            done, _ = wait(running, timeout=WAIT_SECONDS, return_when=FIRST_COMPLETED)
            for future in done:
                i = running.pop(future)
                result, peak = future.result()
                cap.note_peak(peak)
                results[i] = result
                if progress:
                    progress(result)
    return [r for r in results if r is not None]
