"""Backtests for the dashboard: list and read result folders, launch runs.

The backtester is a command line tool (``python -m backtest``, see
``backtest/README.md``) that writes each run to ``backtest/results/<run>/``:
``summary.json`` + ``trades.csv`` for a run, ``sweep.json`` for a sweep. This
service reads those folders, serves the 1-minute bars behind a trade, and
launches the same command as a detached process for runs started from the
dashboard (console output in ``<run>/console.log``, what was asked for in
``<run>/meta.json``). Runs made on the command line show up too.
"""

import contextlib
import csv
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from datetime import date, datetime, timedelta

from backtest import BACKEND_DIR, DATA_DIR, RESULTS_DIR, columnar
from backtest.bars import DataStore
from backtest.performance import scorecard as paper_scorecard
from backtest.performance.reconcile import EXPECTATIONS
from backtest.sim.runner import ALGOS, MULTI_DAY

from app.core.errors import AppError, BadRequestError, NotFoundError
from app.core.market_calendar import NY, is_trading_day, now_ny
from app.services.account_service import account_service
from app.services.algos.algo_service import _pid_alive
from app.services.orders.order_service import order_service
from app.services.orders.position_service import settled_portfolio_items

log = logging.getLogger(__name__)

START_CHECK_SECONDS = 2.5  # a bad argument / missing data ends the process this fast
CLI_RUNNING_SECONDS = 120  # a command-line run without results yet, touched this recently
MAX_BARS = 1500  # bars per chart; longer spans are merged into wider bars
CONSOLE_LINES = 80

_RUN_ID = re.compile(r"^[A-Za-z0-9][\w.\-]*$")
_DIR_NAME = re.compile(r"^(?P<algo>.+)_(?P<kind>run|sweep)_(?P<ts>\d{8}_\d{6})$")
_ASSIGNMENT = re.compile(r"^(sim\.|env\.)?[A-Za-z_]\w*=.+$", re.DOTALL)
_HEADLINE = ("trades", "win_rate", "net_pnl", "profit_factor", "max_drawdown", "sharpe")
_NUMERIC = ("shares", "entry_price", "exit_price", "pnl", "fees", "minutes")


def _read_json(path: str):
    try:
        with open(path) as f:
            return json.load(f)
    except OSError, ValueError:
        return None


def _first_last_day(path: str) -> tuple[str, str, str] | None:
    """Dates of a bar file's first and last rows, and the first row's time of
    day (HH:MM, New York), from its Parquet's date column only."""
    stored = columnar.stored(path)
    if stored is None:
        return None
    import pyarrow.parquet as pq

    dates = pq.read_table(stored, columns=["date"]).column("date")
    if len(dates) == 0:
        return None
    first, last = str(dates[0]), str(dates[-1])
    return first[:10], last[:10], first[11:16]


class BacktestService:
    def __init__(self, results_dir: str = RESULTS_DIR, data_dir: str = DATA_DIR) -> None:
        self.results_dir = results_dir
        self.data_dir = data_dir
        self._procs: dict[str, subprocess.Popen] = {}  # runs this backend launched
        self._data_cache: tuple[tuple, dict] | None = None
        self._account: tuple[str, dict] | None = None  # (day, the last TWS figure IB gave for it)

    # --- what can be run ---

    def data_info(self) -> dict:
        """Symbols and date range of the 1-minute bars a backtest can use, and
        whether they include extended hours (a file starting before 09:30:
        `fetch --ext`). No IB history covers the overnight session (20:00-04:00),
        so no backtest does either."""
        folder = os.path.join(self.data_dir, "1min")
        try:
            names = columnar.names(folder)
            sig = (os.stat(folder).st_mtime, len(names))
        except OSError:
            return {"symbols": [], "first_day": None, "last_day": None, "extended_hours": False}
        if self._data_cache and self._data_cache[0] == sig:
            return self._data_cache[1]
        spans = [s for n in names if (s := _first_last_day(os.path.join(folder, n)))]
        info = {
            "symbols": [n[:-4] for n in names],
            "first_day": min((s[0] for s in spans), default=None),
            "last_day": max((s[1] for s in spans), default=None),
            "extended_hours": any(s[2] < "09:30" for s in spans),
        }
        self._data_cache = (sig, info)
        return info

    def overview(self) -> dict:
        return {
            "runs": self.list_runs(),
            "algos": [{"key": k, "multi_day": k in MULTI_DAY} for k in ALGOS],
            "data": self.data_info(),
        }

    # --- paper scorecard (read only: the saved fills, never IB) ---

    def scorecard(self, day: str | None = None) -> dict:
        """Every algo's real paper trades from the fills `python -m backtest
        scorecard` saved in ``data/executions`` (IB keeps today's fills only, so
        a day shows up here once that ran after its close): the day's closed
        trades, all closed trades so far, open lots and the checks against the
        algo's expectation. ``day`` defaults to the latest saved day."""
        folder = os.path.join(self.data_dir, "executions")
        days = paper_scorecard.saved_days(folder, "9999-12-31")
        if day is not None and day not in days:
            raise NotFoundError(
                f"no saved fills for {day}: saved days are {', '.join(days) or 'none'}"
            )
        day = day or (days[-1] if days else None)
        if day is None:
            return {"day": None, "days": [], "rows": [], "account": None}
        rows = paper_scorecard.build(folder, day)
        for r in rows:
            exp = EXPECTATIONS.get(r["algo"])
            r["expectation"] = (
                {
                    "net_per_trade": exp.net_per_trade,
                    "sd_per_trade": exp.sd_per_trade,
                    "trades_per_day": list(exp.trades_per_day),
                    "min_trades": exp.min_trades,
                    "min_days": exp.min_days,
                    "source": exp.source,
                }
                if exp
                else None
            )
            r["checks"] = [{"status": st, "text": text} for st, text in r["checks"]]
        return {
            "day": day,
            "days": days,
            "upto": paper_scorecard.saved_days(folder, day),
            "rows": rows,
            "account": paper_scorecard.load_account(folder, day),  # the day as TWS shows it
        }

    async def today(self) -> dict | None:
        """Today from the IB session, for the calendar: the fills, the positions and the day as TWS
        shows it. None without a connection or an answer: the saved days are shown alone."""
        try:
            fills = await order_service.get_executions()
            positions = await settled_portfolio_items()
        except AppError as e:
            log.info("calendar without today: %s", e)
            return None
        now = now_ny()
        account = None
        with contextlib.suppress(AppError):
            account = paper_scorecard.account_today(
                await account_service.get_pnl(),
                await account_service.get_account_summary(),
                fills,
                now,
            )
        if account:
            account |= {"at": now.isoformat(timespec="seconds"), "later": 0}
        day = str(now.date())
        # IB's figure isn't read for a minute after a fill: the last one stands, with its time
        if account:
            self._account = (day, account)
        elif self._account and self._account[0] == day:
            account = self._account[1]
        fills = [f for f in fills if paper_scorecard.ny_day(f["time"]) == day]
        # before a trading day's first fill the day is there for what the algos still hold
        if not fills and not is_trading_day(now.date()):
            return None
        return {"day": day, "fills": fills, "positions": positions, "account": account}

    def calendar(self, live: dict | None = None) -> dict:
        """Every saved day's net result for the dashboard's calendar, and the weekdays without a
        session (holidays) from the first saved day's month to the end of this one."""
        days = paper_scorecard.calendar(os.path.join(self.data_dir, "executions"), live)
        if not days:
            return {"days": [], "holidays": []}
        d = date.fromisoformat(days[0]["day"]).replace(day=1)
        end = (now_ny().date().replace(day=1) + timedelta(days=32)).replace(day=1)
        holidays = []
        while d < end:
            if d.weekday() < 5 and not is_trading_day(d):
                holidays.append(str(d))
            d += timedelta(days=1)
        return {"days": days, "holidays": holidays}

    # --- result folders ---

    def _dir(self, run_id: str) -> str:
        path = os.path.join(self.results_dir, run_id)
        if not _RUN_ID.match(run_id) or not os.path.isdir(path):
            raise NotFoundError(f"No backtest '{run_id}'")
        return path

    def _alive(self, run_id: str, meta: dict | None) -> bool:
        proc = self._procs.get(run_id)
        if proc is not None:
            if proc.poll() is None:  # also reaps it once it has exited
                return True
            del self._procs[run_id]
            return False
        pid = (meta or {}).get("pid")
        return bool(pid) and _pid_alive(pid)

    def _entry(self, run_id: str, path: str) -> dict:
        meta = _read_json(os.path.join(path, "meta.json"))
        summary = _read_json(os.path.join(path, "summary.json"))
        sweep = _read_json(os.path.join(path, "sweep.json")) if summary is None else None
        name = _DIR_NAME.match(run_id)
        result = summary or sweep or {}
        kind = "sweep" if sweep else "run" if summary else (meta or name or {"kind": "run"})["kind"]

        if self._alive(run_id, meta):
            status = "running"
        elif summary or sweep:
            status = "done"
        elif meta:
            status = "stopped" if meta.get("stopped") else "failed"
        else:  # started on the command line: no pid to ask
            recent = time.time() - os.stat(path).st_mtime < CLI_RUNNING_SECONDS
            status = "running" if recent else "failed"

        if meta:
            started = meta["started"]
        elif name:
            started = datetime.strptime(name["ts"], "%Y%m%d_%H%M%S").isoformat()
        else:
            started = datetime.fromtimestamp(os.stat(path).st_mtime).isoformat(timespec="seconds")

        days = sorted((summary or {}).get("daily_pnl") or {})
        entry = {
            "id": run_id,
            "kind": kind,
            "algo": result.get("algo") or (meta or {}).get("algo") or (name and name["algo"]),
            "status": status,
            "started": started,
            "source": "dashboard" if meta else "cli",
            "overrides": result.get("overrides") or result.get("fixed") or {},
            "set": (meta or {}).get("set") or [],
            "grid": (meta or {}).get("grid") or [],
            "from": (meta or {}).get("from") or (days[0] if days else None),
            "to": (meta or {}).get("to") or (days[-1] if days else None),
            "headline": None,
            "combos": None,
        }
        if summary:
            entry["headline"] = {k: summary.get(k) for k in _HEADLINE}
        elif sweep and sweep.get("rows"):
            entry["combos"] = len(sweep["rows"])
            entry["headline"] = {k: sweep["rows"][0]["summary"].get(k) for k in _HEADLINE}
        return entry

    @staticmethod
    def _is_run(name: str, path: str) -> bool:
        """A backtest run or sweep: launched here (meta.json), finished on the
        command line (summary / sweep json) or named like one. Research folders
        in results/ (after_close, ttr_r456, ...) are not runs and showed as
        34 "failed" ones on 2026-11-27."""
        return bool(_DIR_NAME.match(name)) or any(
            os.path.exists(os.path.join(path, f))
            for f in ("meta.json", "summary.json", "sweep.json")
        )

    def list_runs(self) -> list[dict]:
        try:
            names = os.listdir(self.results_dir)
        except OSError:
            return []
        runs = [
            self._entry(n, os.path.join(self.results_dir, n))
            for n in names
            if _RUN_ID.match(n)
            and os.path.isdir(os.path.join(self.results_dir, n))
            and self._is_run(n, os.path.join(self.results_dir, n))
        ]
        return sorted(runs, key=lambda r: r["started"], reverse=True)

    @staticmethod
    def _console(path: str) -> list[str]:
        try:
            with open(os.path.join(path, "console.log"), errors="replace") as f:
                return list(deque((ln.rstrip() for ln in f if ln.strip()), maxlen=CONSOLE_LINES))
        except OSError:
            return []

    @staticmethod
    def _trades(path: str) -> list[dict]:
        try:
            with open(os.path.join(path, "trades.csv"), newline="") as f:
                rows = list(csv.DictReader(f))
        except OSError:
            return []
        for row in rows:
            for name in _NUMERIC:
                try:
                    row[name] = float(row.get(name) or 0)
                except ValueError:
                    row[name] = 0.0
        return rows

    def get_run(self, run_id: str) -> dict:
        """One backtest: its list entry plus the summary and round trips (a
        run; positions still open have ``exit_type`` OPEN) or the ranked
        parameter combinations (a sweep), and the console tail."""
        path = self._dir(run_id)
        detail = self._entry(run_id, path)
        console = self._console(path)
        detail["console"] = console
        detail["errors"] = [ln.strip() for ln in console if ln.lstrip().startswith("ERROR")]
        if detail["kind"] == "sweep":
            sweep = _read_json(os.path.join(path, "sweep.json")) or {}
            rows = sweep.get("rows") or []
            detail["params"] = list(rows[0]["params"]) if rows else []
            detail["rows"] = [
                {
                    "params": r["params"],
                    "summary": {k: v for k, v in r["summary"].items() if k != "daily_pnl"},
                    "errors": len(r.get("errors") or []),
                }
                for r in rows
            ]
        else:
            detail["summary"] = _read_json(os.path.join(path, "summary.json"))
            detail["trades"] = self._trades(path)
        return detail

    # --- bars behind a trade ---

    def bars(self, symbol: str, start: datetime, end: datetime) -> dict:
        """1-minute bars of the backtest data between two instants (naive =
        New York), merged into wider bars when the span is long. Rows are
        ``[epoch seconds, open, high, low, close, volume]``."""
        if not re.fullmatch(r"[A-Z0-9.\-]{1,12}", symbol):
            raise BadRequestError(f"Bad symbol '{symbol}'")
        t0, t1 = (d.replace(tzinfo=NY) if d.tzinfo is None else d for d in (start, end))
        if t1 <= t0:
            raise BadRequestError("end must be after start")
        bars = DataStore(self.data_dir).between(symbol, t0.timestamp(), t1.timestamp())
        step = -(-len(bars) // MAX_BARS) if bars else 1
        rows = []
        for i in range(0, len(bars), step):
            chunk = bars[i : i + step]
            rows.append(
                [
                    chunk[0].ts,
                    chunk[0].open,
                    max(b.high for b in chunk),
                    min(b.low for b in chunk),
                    chunk[-1].close,
                    sum(b.volume for b in chunk),
                ]
            )
        return {"symbol": symbol, "minutes": step, "bars": rows}

    # --- launching ---

    def start(
        self,
        algo: str,
        kind: str = "run",
        start: date | None = None,
        end: date | None = None,
        hours: str | None = None,
        overrides: list[str] | None = None,
        grid: list[str] | None = None,
    ) -> dict:
        """Launch ``python -m backtest run|sweep`` detached. ``overrides`` /
        ``grid`` are the command's ``NAME=value`` / ``NAME=v1,v2`` items."""
        if algo not in ALGOS:
            raise BadRequestError(f"'{algo}' can't be backtested (supported: {', '.join(ALGOS)})")
        overrides = [s.strip() for s in overrides or [] if s.strip()]
        grid = [s.strip() for s in grid or [] if s.strip()]
        for item in (*overrides, *grid):
            if not _ASSIGNMENT.match(item):
                raise BadRequestError(f"Expected NAME=value, got '{item}'")
        if kind == "sweep" and not grid:
            raise BadRequestError("A sweep needs at least one grid line (NAME=v1,v2,...)")
        if kind != "sweep":
            grid = []
        if start and end and end < start:
            raise BadRequestError("'to' is before 'from'")
        running = [r["id"] for r in self.list_runs() if r["status"] == "running"]
        if running:
            raise BadRequestError(f"A backtest is already running ({running[0]})")

        now = datetime.now()
        run_id = f"{algo}_{kind}_{now:%Y%m%d_%H%M%S}"
        while os.path.exists(os.path.join(self.results_dir, run_id)):
            run_id += "b"  # two within one second
        out = os.path.join(self.results_dir, run_id)
        os.makedirs(out)
        cmd = [sys.executable, "-m", "backtest", kind, algo, "--out", out, "--data", self.data_dir]
        if start:
            cmd += ["--from", str(start)]
        if end:
            cmd += ["--to", str(end)]
        if hours:
            cmd += ["--hours", hours]
        for item in overrides:
            cmd += ["--set", item]
        for item in grid:
            cmd += ["--grid", item]
        with open(os.path.join(out, "console.log"), "wb") as console:
            proc = subprocess.Popen(
                cmd,
                cwd=BACKEND_DIR,
                stdin=subprocess.DEVNULL,
                stdout=console,
                stderr=subprocess.STDOUT,
                start_new_session=True,  # its own process group: stop kills the workers too
                env=os.environ | {"PYTHONUNBUFFERED": "1"},
            )
        self._procs[run_id] = proc
        meta = {
            "algo": algo,
            "kind": kind,
            "pid": proc.pid,
            "started": now.isoformat(timespec="seconds"),
            "from": str(start) if start else None,
            "to": str(end) if end else None,
            "hours": hours,
            "set": overrides,
            "grid": grid,
        }
        with open(os.path.join(out, "meta.json"), "w") as f:
            json.dump(meta, f, indent=1)

        deadline = time.monotonic() + START_CHECK_SECONDS
        while time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.1)
        if proc.poll() not in (None, 0):
            del self._procs[run_id]
            tail = " | ".join(self._console(out)[-3:]) or f"exit code {proc.returncode}"
            shutil.rmtree(out, ignore_errors=True)
            raise BadRequestError(f"Backtest did not start: {tail}")
        return {"id": run_id, "pid": proc.pid, "status": "started"}

    def stop(self, run_id: str) -> dict:
        path = self._dir(run_id)
        meta = _read_json(os.path.join(path, "meta.json"))
        if not meta or not self._alive(run_id, meta):
            raise BadRequestError(f"{run_id} is not running (or wasn't started from the dashboard)")
        meta["stopped"] = True
        with open(os.path.join(path, "meta.json"), "w") as f:
            json.dump(meta, f, indent=1)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(meta["pid"], signal.SIGTERM)
        return {"id": run_id, "status": "stopped"}

    def delete(self, run_id: str) -> dict:
        path = self._dir(run_id)
        if self._alive(run_id, _read_json(os.path.join(path, "meta.json"))):
            raise BadRequestError(f"{run_id} is still running; stop it first")
        shutil.rmtree(path)
        return {"id": run_id, "status": "deleted"}


backtest_service = BacktestService()
