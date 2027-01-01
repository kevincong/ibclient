"""Futures daily history: each contract's bars from IB, and one continuous series per market.

``fetch`` asks the running backend (``/futures/chain/{root}?expired=true``, ``/futures/history``)
for every contract of the months a market holds, the expired ones IB still lists included (about
two years back, probed 2026-12-27), and saves per market::

    backtest/data/futures/<ROOT>/contracts.json        every contract ever listed here, by local symbol
    backtest/data/futures/<ROOT>/<LOCAL>.parquet       its daily bars (rows with volume only)
    backtest/data/futures/<ROOT>/continuous.parquet    the stitched series (``stitch``)

``contracts.json`` keeps contracts IB has stopped listing, A contract is fetched
until one fetch after its expiry (then marked ``final`` there), and new bars are merged into the
saved ones: IB drops expired contracts after about two years, so the folder is backed up (market
tier).

``stitch`` holds on each day the contract ``app/core/market/futures.active_contract`` names, the same
call the algo will make, and back-adjusts by difference: at each roll, the new contract's close
minus the old one's on the last day before it (both trade then) is added to every earlier price.
Signals read the adjusted columns (in price points: difference-adjusted prices can sit near zero
or below it, so returns in percent would break); P&L reads the raw price of the contract held.
The series starts where the data can name the contract held: on the first listed contract's
roll day, since which contract was held before it needs the one before it (not listed).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import date, timedelta

import httpx

from app.core.market import futures as fut
from backtest import columnar

FUTURES_DIR = "backtest/data/futures"
BAR_COLUMNS = ["date", "open", "high", "low", "close", "volume"]
FINAL_WITHIN = 7  # days: an expired contract whose bars end sooner before its expiry has them all
SERIES_COLUMNS = [
    "date",
    "contract",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "adj_open",
    "adj_high",
    "adj_low",
    "adj_close",
    "roll",
]


def _contract(row: dict) -> fut.FutureContract:
    return fut.FutureContract(
        con_id=int(row["conId"]),
        root=row["root"],
        local_symbol=row["localSymbol"],
        expiry=date.fromisoformat(row["expiry"]),
        multiplier=float(row["multiplier"]),
        min_tick=float(row["minTick"]),
        exchange=row["exchange"],
        trading_class=row["tradingClass"],
    )


def _folder(base: str, root: str) -> str:
    return os.path.join(base, root)


def load_contracts(base: str, root: str) -> list[fut.FutureContract]:
    try:
        with open(os.path.join(_folder(base, root), "contracts.json")) as f:
            rows = json.load(f)
    except FileNotFoundError:
        return []
    return sorted((_contract(r) for r in rows.values()), key=lambda c: c.expiry)


def load_bars(base: str, root: str, local: str) -> dict[str, dict]:
    """A contract's saved daily bars by date ({} when none were saved)."""
    path = os.path.join(_folder(base, root), f"{local}.csv")
    if not columnar.exists(path):
        return {}
    return {r["date"]: {k: float(r[k]) for k in BAR_COLUMNS[1:]} for r in columnar.dict_rows(path)}


def load_continuous(base: str, root: str) -> list[dict]:
    """The stitched series as saved by ``fetch`` / ``rebuild`` (prices as floats); [] if none."""
    path = os.path.join(_folder(base, root), "continuous.csv")
    out: list[dict] = []
    if not columnar.exists(path):
        return out
    for r in columnar.dict_rows(path):
        row: dict = {k: float(r[k]) for k in SERIES_COLUMNS if k not in ("date", "contract")}
        row["date"], row["contract"] = r["date"], r["contract"]
        row["roll"] = int(row["roll"])
        out.append(row)
    return out


# --- stitching (pure) ---


@dataclass
class Stitched:
    rows: list[dict]
    rolls: list[dict] = field(default_factory=list)  # date, from, to, gap, bridged on
    missing: list[str] = field(default_factory=list)  # days the held contract has no bar


def stitch(
    m: fut.Market, chain: list[fut.FutureContract], bars: dict[str, dict[str, dict]]
) -> Stitched:
    """The continuous series of ``m`` from the contracts' daily bars (``bars``: local symbol ->
    date -> bar). A day is kept when the contract held that day has a bar on it; the business
    days (NYSE calendar) it lacks one are listed in ``missing``, as are the days another
    contract has a bar but the held one doesn't. A roll whose two contracts share no day before it
    adjusts by 0 and is reported with ``bridged`` None."""
    held = fut.holdable(m, chain)
    if len(held) < 2:
        return Stitched([])
    start = fut.roll_day(m, held[0])  # from here on the data names the contract held
    days_set = {d for c in held for d in bars.get(c.local_symbol, {})}
    if days_set:  # and every business day up to the last bar: a day no contract has is missing too
        day, last = start, date.fromisoformat(max(days_set))
        while day <= last:
            if fut.is_business_day(day):
                days_set.add(day.isoformat())
            day += timedelta(days=1)
    days = sorted(days_set)
    raw: list[tuple[str, fut.FutureContract, dict]] = []
    missing = []
    for d in days:
        day = date.fromisoformat(d)
        if day < start:
            continue
        c, _ = fut.active_contract(m, chain, day)
        if c is None:
            continue
        bar = bars.get(c.local_symbol, {}).get(d)
        if bar is None:
            missing.append(d)
            continue
        raw.append((d, c, bar))
    # gaps, latest roll first: each one shifts every earlier price
    offsets = [0.0] * len(raw)
    rolls = []
    shift = 0.0
    for i in range(len(raw) - 1, -1, -1):
        offsets[i] = shift
        if i == 0 or raw[i - 1][1].con_id == raw[i][1].con_id:
            continue
        old, new = raw[i - 1][1], raw[i][1]
        old_bars, new_bars = bars.get(old.local_symbol, {}), bars.get(new.local_symbol, {})
        shared = [d for d in sorted(old_bars) if d < raw[i][0] and d in new_bars]
        bridged = shared[-1] if shared else None
        gap = new_bars[bridged]["close"] - old_bars[bridged]["close"] if bridged else 0.0
        shift += gap
        rolls.append(
            {
                "date": raw[i][0],
                "from": old.local_symbol,
                "to": new.local_symbol,
                "gap": gap,
                "bridged": bridged,
            }
        )
    rows = []
    for i, (d, c, bar) in enumerate(raw):
        o = offsets[i]
        rows.append(
            {
                "date": d,
                "contract": c.local_symbol,
                **{k: bar[k] for k in BAR_COLUMNS[1:]},
                "adj_open": bar["open"] + o,
                "adj_high": bar["high"] + o,
                "adj_low": bar["low"] + o,
                "adj_close": bar["close"] + o,
                "roll": int(i > 0 and raw[i - 1][1].con_id != c.con_id),
            }
        )
    rolls.reverse()
    return Stitched(rows, rolls, missing)


# --- fetching from the backend ---


def _wanted(m: fut.Market, chain: list[fut.FutureContract], today: date) -> list:
    """The holdable contracts up to the next one to hold: later ones trade little yet."""
    held = fut.holdable(m, chain)
    _, nxt = fut.active_contract(m, chain, today)
    last = nxt.expiry if nxt else max((c.expiry for c in held), default=today)
    return [c for c in held if c.expiry <= last]


def _save_contracts(path: str, known: dict) -> None:
    with open(path + ".tmp", "w") as f:
        json.dump(known, f, indent=1, sort_keys=True)
    os.replace(path + ".tmp", path)


def rebuild(base: str, root: str) -> Stitched:
    """Stitch a market again from its saved contracts and bars, and save the series."""
    m = fut.MARKETS[root]
    chain = load_contracts(base, root)
    bars = {c.local_symbol: load_bars(base, root, c.local_symbol) for c in chain}
    out = stitch(m, chain, bars)
    if out.rows:
        columnar.write_rows(
            os.path.join(_folder(base, root), "continuous.csv"), SERIES_COLUMNS, out.rows
        )
    return out


def fetch(
    backend_url: str,
    roots: list[str],
    base: str = FUTURES_DIR,
    today: date | None = None,
    say=print,
    transport: httpx.BaseTransport | None = None,
) -> list[str]:
    """Fetch and stitch each market. Returns what is incomplete, one line each (empty = all done)."""
    today = today or date.today()
    incomplete: list[str] = []
    with httpx.Client(base_url=backend_url, timeout=90.0, transport=transport) as http:

        def get(path: str, **params):
            try:
                r = http.get(path, params=params)
                body = r.json()
            except (httpx.HTTPError, ValueError) as e:
                return None, str(e)
            if r.status_code >= 400 or not body.get("success"):
                return None, str(body.get("detail") or f"HTTP {r.status_code}")
            return body["data"], None

        for root in dict.fromkeys(r.strip().upper() for r in roots if r.strip()):
            m = fut.market(root)
            if m is None:
                incomplete.append(f"{root}: not a known futures market")
                continue
            data, error = get(f"/futures/chain/{root}", expired="true")
            if error:
                incomplete.append(f"{root}: chain: {error}")
                continue
            folder = _folder(base, root)
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, "contracts.json")
            try:
                with open(path) as f:
                    known = json.load(f)
            except FileNotFoundError:
                known = {}
            for row in data["contracts"]:
                final = known.get(row["localSymbol"], {}).get("final", False)
                known[row["localSymbol"]] = {
                    k: row[k]
                    for k in (
                        "conId",
                        "root",
                        "localSymbol",
                        "expiry",
                        "multiplier",
                        "minTick",
                        "exchange",
                        "tradingClass",
                    )
                } | ({"final": True} if final else {})
            _save_contracts(path, known)
            chain = sorted((_contract(r) for r in known.values()), key=lambda c: c.expiry)
            got = 0
            for c in _wanted(m, chain, today):
                bars_path = os.path.join(folder, f"{c.local_symbol}.csv")
                if known[c.local_symbol].get("final"):
                    continue  # fetched after its expiry: these bars don't change
                rows, error = get(
                    f"/futures/history/{c.con_id}",
                    duration="1 Y",
                    end=min(c.expiry, today).isoformat(),
                )
                if error:
                    incomplete.append(f"{root} {c.local_symbol}: history: {error}")
                    continue
                kept = [
                    {k: b[k] for k in BAR_COLUMNS} for b in rows["bars"] if b.get("volume")
                ]  # IB pads days before a contract traded with flat, zero-volume bars
                if kept:
                    # merged, never replaced: IB's year back from today, or what it still has of
                    # an old contract, can start later than what an earlier run saved
                    saved = load_bars(base, root, c.local_symbol)
                    saved.update({b["date"]: {k: b[k] for k in BAR_COLUMNS[1:]} for b in kept})
                    merged = [{"date": d, **saved[d]} for d in sorted(saved)]
                    columnar.write_rows(bars_path, BAR_COLUMNS, merged)
                    got += 1
                if c.expiry < today:
                    # an empty or short answer is also what IB gives while it refuses history
                    # (another login), and IB drops the contract after ~2 years: ask again
                    last = max(load_bars(base, root, c.local_symbol), default=None)
                    if last and (c.expiry - date.fromisoformat(last)).days <= FINAL_WITHIN:
                        known[c.local_symbol]["final"] = True
                        _save_contracts(path, known)
                    else:
                        incomplete.append(
                            f"{root} {c.local_symbol}: expired {c.expiry}, bars end "
                            f"{last or 'nowhere'}: asked again next time"
                        )
            out = rebuild(base, root)
            first = out.rows[0]["date"] if out.rows else "-"
            last = out.rows[-1]["date"] if out.rows else "-"
            say(
                f"{root}: {got} contracts fetched, {len(chain)} known; series {len(out.rows)} days "
                f"{first}..{last}, {len(out.rolls)} rolls, {len(out.missing)} days without the "
                f"held contract's bar"
            )
            for r in out.rolls:
                if r["bridged"] is None:
                    incomplete.append(
                        f"{root}: roll {r['from']} -> {r['to']} on {r['date']}: no shared day"
                    )
    return incomplete
