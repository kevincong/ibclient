"""Per-algo share ownership, persisted across runs (``logs/<owner>.owned.json``)."""

import json
import os

from app.core import clock
from utils import run_logger

# A fresh fill may not show in /positions/ yet: don't shrink or drop its
# ownership record for this long.
OWNED_SETTLE_SECONDS = 60.0


class OwnershipLedger:
    """Shares an algo opened, per symbol (signed: + long, - short), persisted
    in ``logs/<owner>.owned.json`` across runs.

    Several algos and manual orders (dashboard, Claude app via MCP) share one
    account, so on restart an algo must adopt only what it opened itself — a
    position placed by hand must never get an algo's stops, profit-taking or
    end-of-day flatten. Updated from the algo's own fills; shrunk to what the
    broker actually holds on every positions read (stops/take-profits that
    filled at the broker, closes), so it never claims manual shares.
    """

    def __init__(self, owner: str, log_dir: str | None = None) -> None:
        self.path = os.path.join(log_dir or run_logger.LOG_DIR, f"{owner}.owned.json")
        self._data: dict[str, dict] = self._load()

    def _load(self) -> dict[str, dict]:
        try:
            with open(self.path) as f:
                data = json.load(f)
            return {s: e for s, e in data.items() if isinstance(e, dict) and e.get("shares")}
        except OSError, ValueError:
            return {}

    def _save(self) -> None:
        run_logger.write_atomic(self.path, json.dumps(self._data, indent=1, sort_keys=True))

    def shares(self, symbol: str) -> float:
        return float(self._data.get(symbol, {}).get("shares") or 0.0)

    def snapshot(self) -> dict[str, float]:
        return {s: self.shares(s) for s in self._data}

    def add(self, symbol: str, delta: float) -> None:
        """Record this algo's fill: + bought, - sold."""
        new = self.shares(symbol) + delta
        if abs(new) < 1e-9:
            self._data.pop(symbol, None)
        else:
            self._data[symbol] = {"shares": new, "updated": clock.time()}
        self._save()

    def cap(self, symbol: str, shares: float) -> None:
        """This algo owns at most ``shares`` (unsigned) of ``symbol`` now: one of its own broker
        orders (a stop or trail) sold the rest. Idempotent, unlike ``add``: a ``sync`` that already
        shrank it to the account's holding isn't counted twice. 0 drops the symbol. On a symbol
        others also hold the account's position can't say what this algo still owns; this can."""
        owned = self.shares(symbol)
        if not owned or abs(owned) <= shares:
            return
        if shares <= 0:
            self._data.pop(symbol, None)
        else:
            self._data[symbol] = {
                "shares": shares if owned > 0 else -shares,
                "updated": clock.time(),
            }
        self._save()

    def sync(self, positions: dict[str, dict]) -> None:
        """Shrink to the broker's actual holdings: drop symbols that are flat
        (or flipped), cap the rest. Never grows — manual shares added to the
        same symbol stay unowned."""
        changed = False
        now = clock.time()
        for symbol, entry in list(self._data.items()):
            if now - float(entry.get("updated") or 0) < OWNED_SETTLE_SECONDS:
                continue
            held = float((positions.get(symbol) or {}).get("position") or 0)
            owned = float(entry["shares"])
            if held == 0 or (held > 0) != (owned > 0):
                del self._data[symbol]
                changed = True
            elif abs(held) < abs(owned):
                entry["shares"] = held
                changed = True
        if changed:
            self._save()

    def owned(self, positions: dict[str, dict]) -> dict[str, dict]:
        """The broker positions this algo owns, capped at its own shares."""
        result = {}
        for symbol in self._data:
            pos = positions.get(symbol)
            held = float((pos or {}).get("position") or 0)
            owned = self.shares(symbol)
            if pos and held and (held > 0) == (owned > 0):
                capped = min(abs(held), abs(owned)) * (1 if held > 0 else -1)
                result[symbol] = {**pos, "position": capped}
        return result
