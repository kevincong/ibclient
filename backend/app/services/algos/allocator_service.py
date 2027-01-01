"""The allocator's data and settings (the rules: ``app/core/allocator.py``).

All of it is kept in ``backtest/data/allocator`` (backed up like the recordings):

  * ``settings.json``: as last changed on the dashboard; no file = the defaults.
  * ``changes.jsonl``: every change of them, when, by whom and why, with the old and the new values.
  * ``<day>.json``: the sizes given to the algos: what was decided, and what the result of a trade
    opened that day must be divided by before the next risk weights are taken from it, else a smaller size
    would read as a calmer algo. Beside them (``would``) what each algo would have been given with
    both parts switched on: the allocator's paper record while its switches are off. Only ``sizes`` is
    divided by.
"""

import json
import logging
import os
from datetime import date, timedelta
from pathlib import Path

from backtest import DATA_DIR
from backtest.performance import scorecard

from app.core import allocator as rules
from app.core.errors import AppError, BadRequestError, NotFoundError
from app.core.market_calendar import is_trading_day, now_ny, sessions_before
from app.services.algos.algo_service import ALGOS as REGISTRY
from app.services.market.market_service import market_service

log = logging.getLogger(__name__)
TITLES = {a["key"]: a["title"] for a in REGISTRY if a.get("trades", True)}  # every trading algo


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".tmp")
    part.write_text(json.dumps(data, indent=1))
    part.replace(path)


class AllocatorService:
    def __init__(self) -> None:
        self.folder = Path(DATA_DIR) / "allocator"
        self.executions = os.path.join(DATA_DIR, "executions")
        self._state: tuple[date, dict] | None = None
        self._results: tuple[tuple, dict] | None = None

    # --- settings ---

    def settings(self) -> rules.Settings:
        """As saved; the defaults when there are none. A broken file is logged and changes nothing."""
        try:
            return rules.Settings.model_validate_json((self.folder / "settings.json").read_text())
        except FileNotFoundError:
            return rules.Settings()
        except (OSError, ValueError) as e:
            log.error("allocator settings can't be read, the defaults apply: %s", e)
            return rules.Settings()

    def save(self, settings: rules.Settings, by: str, why: str = "") -> None:
        """``by``: who changed them (the request's tag, or the program that did)."""
        if unknown := set(settings.algos) - set(TITLES):
            raise BadRequestError(f"No such algo: {', '.join(sorted(unknown))}")
        old, new = self.settings().model_dump(), settings.model_dump()
        changed = {k: [old[k], new[k]] for k in new if old[k] != new[k]}
        if not changed:
            return
        _write(self.folder / "settings.json", new)
        at = now_ny().isoformat(timespec="seconds")
        log.info("allocator settings changed by %s: %s", by, changed)
        with (self.folder / "changes.jsonl").open("a") as f:
            f.write(json.dumps({"at": at, "by": by, "why": why, "changed": changed}) + "\n")

    def last_change(self) -> dict | None:
        try:
            return json.loads((self.folder / "changes.jsonl").read_text().splitlines()[-1])
        except OSError, ValueError, IndexError:
            return None

    # --- what it goes by ---

    @staticmethod
    def day() -> date:
        """Today, or the next trading day while there is none."""
        day = now_ny().date()
        while not is_trading_day(day):
            day += timedelta(days=1)
        return day

    async def market(self) -> dict:
        """{state, vix, ratio}: the market before the day's open; read once a day, state None = unknown."""
        day = self.day()
        if self._state and self._state[0] == day:
            return self._state[1]
        closes: list[dict[str, float]] = []
        for index in ("VIX", "VIX3M"):
            try:
                bars = await market_service.get_history(
                    index, "1 day", "1 M", use_rth=True, index="CBOE"
                )
            except AppError as e:
                log.warning("allocator: %s can't be read (%s)", index, e)
                bars = []
            closes.append({str(b["date"])[:10]: float(b["close"]) for b in bars if b.get("close")})
        vix, vix3m = closes
        days = sessions_before(day, rules.RATIO_DAYS)
        found = {
            "state": rules.classify(vix, vix3m, days),
            "vix": vix.get(days[-1]),
            "vix3m": vix3m.get(days[-1]),
        }
        if found["state"] and found["vix3m"]:
            self._state = (day, found)  # complete: it can't change during the day
        return found

    def _kept(self, day: str) -> dict:
        """The day's file: {market, sizes, would}; {} when there is none or it can't be read."""
        try:
            kept = json.loads((self.folder / f"{day}.json").read_text())
        except OSError, ValueError:
            return {}
        return kept if isinstance(kept, dict) else {}

    def _given(self, day: str) -> dict:
        sizes = self._kept(day).get("sizes")
        return sizes if isinstance(sizes, dict) else {}

    def _shadow(self, day: str) -> dict:
        would = self._kept(day).get("would")
        return would if isinstance(would, dict) else {}

    def _unsure(self, day: str) -> list:
        """The algos whose size was given without all of the market's figures."""
        unsure = self._kept(day).get("unsure")
        return unsure if isinstance(unsure, list) else []

    def results(self) -> dict[str, list[float]]:
        """Each algo's dollars by session, from its first trade to the end of last month (the weights change
        once a month). A trade counts on the day it closed, at the usual size: divided by the one its algo had
        on the day it was opened."""
        month = str(self.day().replace(day=1))
        days = [
            d
            for d in scorecard.saved_days(self.executions, "9999-12-31")
            if d < month and is_trading_day(date.fromisoformat(d))
        ]
        if self._results and self._results[0] == tuple(days):
            return self._results[1]
        closed = scorecard.closed_trades(self.executions)
        at = {d: i for i, d in enumerate(days)}
        out: dict[str, list[float]] = {}
        for key in TITLES:
            rows, first = [0.0] * len(days), len(days)
            for t in closed.get(key, []):
                begun, over = (scorecard.ny_day(t[k]) for k in ("entry_time", "exit_time"))
                if over in at:
                    rows[at[over]] += t["pnl"] / (self._given(begun).get(key) or 1.0)
                    first = min(first, at[over])
            out[key] = rows[first:]
        self._results = (tuple(days), out)
        return out

    # --- answers ---

    def _weights(self, settings: rules.Settings, need: int = rules.RISK_DAYS) -> dict[str, float]:
        """Among the algos that follow the risk part."""
        results = {k: v for k, v in self.results().items() if settings.of(k).by_risk}
        return rules.risk_weights(results, need)

    async def size(self, key: str) -> dict:
        """For an algo about to buy: one size a day, recorded the first time it asks."""
        if key not in TITLES:
            raise NotFoundError(f"The allocator knows no trading algo {key}")
        # Also after a restart of the algo, or a change of the settings meanwhile.
        if (before := self._decided(key)) is not None:
            if key not in self._shadow(str(self.day())):
                market = await self.market()
                self._record(key, before, self._would(key, self.settings(), market), market, True)
            return {"size": before, "why": "as given earlier today"}
        settings, market = self.settings(), await self.market()
        own, why = settings.of(key), []
        weights = self._weights(settings) if settings.by_risk and own.by_risk else {}
        if settings.by_state and own.by_state:
            why.append(f"market {market['state'] or 'state unknown'}")
        if settings.by_risk and own.by_risk:
            why.append(f"risk x {weights[key]:.2f}" if key in weights else "risk: too few sessions")
        size = rules.size(key, settings, market["state"], weights)
        sure = not (settings.by_state and own.by_state) or bool(market["state"] and market["vix3m"])
        self._record(key, size, self._would(key, settings, market), market, sure)
        return {"size": size, "why": ", ".join(why) or "the usual size"}

    def _decided(self, key: str) -> float | None:
        """The size given today. None before the first, or when that one was given without all of the
        market's figures: then the next question is answered anew."""
        day = str(self.day())
        return None if key in self._unsure(day) else self._given(day).get(key)

    def _would(self, key: str, settings: rules.Settings, market: dict) -> float | None:
        """The size with both parts on, for the record only: whatever goes wrong here (it reads every saved
        fill, which the answer doesn't need while risk is off), the algo still gets its answer."""
        both = settings.model_copy(update={"by_state": True, "by_risk": True})
        if settings.of(key).by_state and not (market["state"] and market["vix3m"]):
            return None  # not a guess: worked out when it is asked again
        try:
            return rules.size(key, both, market["state"], self._weights(both))
        except Exception as e:
            log.warning("allocator: what %s would have been given isn't recorded (%s)", key, e)
            return None

    def _record(self, key: str, size: float, would: float | None, market: dict, sure: bool) -> None:
        """``size`` as given; ``would``: with both parts switched on (the shadow record), None = unknown;
        ``sure``: the market's figures it needed were all there."""
        day = str(self.day())
        kept = self._kept(day)
        given, shadow = self._given(day), self._shadow(day)
        shadow = shadow if would is None else shadow | {key: would}
        unsure = [k for k in self._unsure(day) if k != key] + ([] if sure else [key])
        new = {"market": market, "sizes": given | {key: size}, "would": shadow, "unsure": unsure}
        if {k: v for k, v in new.items() if k != "market"} == {
            k: v for k, v in kept.items() if k != "market"
        }:
            return
        try:
            _write(self.folder / f"{day}.json", new)
        except OSError as e:
            log.error("allocator: the day's sizes can't be saved (%s)", e)

    async def overview(self) -> dict:
        """For the dashboard: the settings, the market, and each algo's size with its parts, the risk
        part also while it is off."""
        settings, market = self.settings(), await self.market()
        results, ready = self.results(), self._weights(settings)
        longest = max((len(v) for k, v in results.items() if settings.of(k).by_risk), default=0)
        soon = ready or (self._weights(settings, longest) if longest >= rules.PREVIEW_DAYS else {})
        both = settings.model_copy(update={"by_state": True, "by_risk": True})
        state, given = market["state"], self._given(str(self.day()))
        return {
            "day": str(self.day()),
            "settings": settings.model_dump()
            | {"algos": {k: settings.of(k).model_dump() for k in TITLES}},
            "market": market,
            "risk_days": rules.RISK_DAYS,
            "last_change": self.last_change(),
            "algos": [
                {
                    "key": k,
                    "title": title,
                    "why_not": rules.reasons(k),
                    "state_size": settings.state_sizes[state]
                    if state and settings.of(k).by_state
                    else None,
                    "risk_size": round(soon[k], 2) if k in soon else None,
                    "sessions": len(results[k]),
                    "risk_ready": k in ready,
                    "size": rules.size(k, settings, state, ready) if k not in given else given[k],
                    "given": k in given,  # today already: it stays until tomorrow or a restart
                    "with_both": rules.size(k, both, state, soon),
                }
                for k, title in TITLES.items()
            ],
        }


allocator_service = AllocatorService()
