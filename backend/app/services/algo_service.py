"""Read-only view of the standalone trading algos for the dashboard.

The algos run as separate processes and talk to this backend over HTTP, so
the backend has no in-memory state about them. What it can see is on disk:
each run writes ``backend/algo/logs/<key>_<YYYYmmdd_HHMMSS>.log`` and a
``<key>.pid`` marker (see ``algo/run_logger.py``). From those this service
reports whether each algo is running, and summarizes its latest run by
classifying log lines into events (orders, fills, exits, risk, errors).
"""

import os
import re
from collections import deque
from datetime import datetime

from app.core.errors import NotFoundError

LOG_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "algo", "logs")

ALGOS = [
    {
        "key": "top_trade_rate",
        "title": "Top Trade Rate",
        "script": "top_trade_rate_algo.py",
        "style": "Momentum",
        "summary": "Scans the most active stocks, enters genuine uptrends with a "
        "vol-scaled stop, banks half at +0.5x stop, trails the runner.",
        "sessions": ["RTH"],
        "horizon": "Intraday",
    },
    {
        "key": "orb",
        "title": "Opening Range Breakout",
        "script": "opening_range_breakout_algo.py",
        "style": "Breakout",
        "summary": "Buys volume-confirmed breaks of the 9:30-9:45 range on liquid "
        "high-beta names; breakeven at +1R, trails at +2R.",
        "sessions": ["RTH"],
        "horizon": "Intraday",
    },
    {
        "key": "vwap_reversion",
        "title": "VWAP Reversion",
        "script": "vwap_reversion_algo.py",
        "style": "Mean reversion",
        "summary": "Buys index ETFs stretched 2 sigma below session VWAP with a "
        "washed-out RSI; targets VWAP, 60-min time stop.",
        "sessions": ["RTH"],
        "horizon": "Intraday",
    },
    {
        "key": "order_flow_imbalance",
        "title": "Order Flow Imbalance",
        "script": "order_flow_imbalance_algo.py",
        "style": "Microstructure",
        "summary": "Scalps persistent Level 2 bid/ask imbalance with a Stoikov "
        "microprice; small target/stop, daily trade and loss caps.",
        "sessions": ["RTH"],
        "horizon": "Scalp",
    },
    {
        "key": "news_sentiment",
        "title": "News Sentiment",
        "script": "news_sentiment_algo.py",
        "style": "Event-driven",
        "summary": "Trades fresh, materially bullish headlines; software stop, "
        "trail armed once +$3/share is locked. Bearish news force-exits.",
        "sessions": ["RTH", "EXT", "OVERNIGHT"],
        "horizon": "Intraday",
    },
    {
        "key": "soxl_soxs",
        "title": "SOXL / SOXS Momentum",
        "script": "soxl_soxs_momentum_algo.py",
        "style": "Regime switch",
        "summary": "Holds the leveraged semiconductor side with momentum (or "
        "flat), with hysteresis and a minimum hold to avoid churn.",
        "sessions": ["RTH", "EXT", "OVERNIGHT"],
        "horizon": "Intraday",
    },
    {
        "key": "etf_dual_momentum",
        "title": "ETF Dual Momentum",
        "script": "etf_dual_momentum_algo.py",
        "style": "Trend following",
        "summary": "Holds the strongest risk ETF while it beats T-bills, else "
        "rotates to bonds. Decided daily near the close.",
        "sessions": ["RTH"],
        "horizon": "Multi-month",
    },
    {
        "key": "pairs_stat_arb",
        "title": "Pairs Stat Arb",
        "script": "pairs_stat_arb_algo.py",
        "style": "Market neutral",
        "summary": "Trades z-score divergences of cointegrated ETF pairs, "
        "long the cheap leg and short the rich one; exits on convergence.",
        "sessions": ["RTH"],
        "horizon": "Multi-day",
    },
]
_BY_KEY = {a["key"]: a for a in ALGOS}

# Ordered: the first matching kind wins ("filled ... | stop @" is a fill).
_KINDS = [
    ("error", re.compile(r"error|failed|FAILED|unavailable", re.IGNORECASE)),
    ("fill", re.compile(r"\bfilled\b|\bentered\b|BOUGHT|rotated in|pair open|partial fill")),
    (
        "exit",
        re.compile(r"\bexited\b|\bexit\b|closed|SOLD|rotated out|flatten|banked|unwinding"),
    ),
    ("order", re.compile(r"\b(BUY|SELL)\b")),
    ("risk", re.compile(r"stop(?!ping)|trail|breakeven|paused|cooldown|loss limit|suppressed")),
    ("skip", re.compile(r"skip|drop:|did not fill|unfilled|no trade|deferred")),
]
_LINE = re.compile(r"^\[(?P<time>[\d\-: ]+)\]\s*(?P<text>.*)$")
_SYMBOL = re.compile(r"^\[(?P<sym>[A-Z0-9./]+)\]")
_REALIZED = re.compile(r"(?:realized|pnl)=(?P<v>[+-]?\d+(?:\.\d+)?)")
_RUN_FILE = re.compile(r"^(?P<key>.+)_(?P<ts>\d{8}_\d{6})\.log$")


def classify(text: str) -> str:
    for kind, pattern in _KINDS:
        if pattern.search(text):
            return kind
    return "info"


def parse_line(raw: str) -> dict:
    raw = raw.rstrip("\n")
    m = _LINE.match(raw)
    time, text = (m["time"], m["text"]) if m else (None, raw)
    sym = _SYMBOL.match(text)
    return {
        "time": time,
        "text": text,
        "kind": classify(text),
        "symbol": sym["sym"] if sym else None,
    }


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by another user
    except OSError:
        return False
    return True


class AlgoService:
    def __init__(self, log_dir: str = LOG_DIR) -> None:
        self.log_dir = log_dir
        # path -> ((mtime, size), summary): logs only grow, so re-read on change.
        self._summary_cache: dict[str, tuple[tuple[float, int], dict]] = {}

    def _latest_log(self, key: str) -> str | None:
        try:
            names = os.listdir(self.log_dir)
        except OSError:
            return None
        runs = [
            n for n in names if (m := _RUN_FILE.match(n)) and m["key"] == key and n.endswith(".log")
        ]
        return os.path.join(self.log_dir, max(runs)) if runs else None

    def _running_pid(self, key: str) -> int | None:
        try:
            with open(os.path.join(self.log_dir, f"{key}.pid")) as f:
                pid = int(f.read().strip())
        except OSError, ValueError:
            return None
        return pid if _pid_alive(pid) else None

    def _summarize(self, path: str) -> dict:
        stat = os.stat(path)
        sig = (stat.st_mtime, stat.st_size)
        cached = self._summary_cache.get(path)
        if cached and cached[0] == sig:
            return cached[1]

        counts = {kind: 0 for kind, _ in _KINDS} | {"info": 0}
        realized, lines, last = 0.0, 0, None
        symbols: dict[str, None] = {}  # symbols this run got fills in, first-seen order
        with open(path, errors="replace") as f:
            for raw in f:
                if not raw.strip():
                    continue
                entry = parse_line(raw)
                counts[entry["kind"]] += 1
                if entry["kind"] == "fill" and entry["symbol"]:
                    symbols[entry["symbol"]] = None
                if entry["kind"] == "exit" and (m := _REALIZED.search(entry["text"])):
                    realized += float(m["v"])
                lines += 1
                last = entry
        started = _RUN_FILE.match(os.path.basename(path))["ts"]
        summary = {
            "file": os.path.basename(path),
            "started_at": datetime.strptime(started, "%Y%m%d_%H%M%S").isoformat(),
            "last_activity": datetime.fromtimestamp(stat.st_mtime).isoformat(),
            "lines": lines,
            "counts": counts,
            "realized": round(realized, 2),
            "symbols": list(symbols),
            "last_line": last,
        }
        self._summary_cache[path] = (sig, summary)
        return summary

    def list_algos(self) -> list[dict]:
        result = []
        for algo in ALGOS:
            path = self._latest_log(algo["key"])
            pid = self._running_pid(algo["key"])
            result.append(
                {
                    **algo,
                    "running": pid is not None,
                    "pid": pid,
                    "last_run": self._summarize(path) if path else None,
                }
            )
        return result

    def tail(self, key: str, lines: int = 200) -> dict:
        if key not in _BY_KEY:
            raise NotFoundError(f"Unknown algo '{key}'")
        path = self._latest_log(key)
        if path is None:
            return {"key": key, "file": None, "lines": []}
        with open(path, errors="replace") as f:
            tail = deque((ln for ln in f if ln.strip()), maxlen=lines)
        return {
            "key": key,
            "file": os.path.basename(path),
            "lines": [parse_line(ln) for ln in tail],
        }


algo_service = AlgoService()
