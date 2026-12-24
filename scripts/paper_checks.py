"""What the smoke tests with paper orders share (agent_smoke.py, algo_smoke.py): the report, when they may
run, and how they end. Not a command."""

import asyncio

from backtest.redact import mask
from fee_probe import algo_symbols, check_health

from utils import BackendClient


class Report:
    def __init__(self) -> None:
        self.failed = 0

    def __call__(self, ok: bool | None, what: str, detail: object = "") -> bool:
        """``ok`` None: skipped."""
        word = "SKIP" if ok is None else "PASS" if ok else "FAIL"
        self.failed += ok is False
        print(mask(f"{word}  {what}{f': {detail}' if detail != '' else ''}"))
        return bool(ok)


async def refusal(client: BackendClient, symbol: str) -> list[str]:
    """Why no order may be sent (empty: go)."""
    bad = check_health(await client.get("/health") or {})
    algos = (await client.get("/algos/") or {}).get("data") or []
    if symbol in algo_symbols(algos):
        bad.append(f"{symbol} is an algo's")
    if ((await client.positions_or_none() or {}).get(symbol) or {}).get("position"):
        bad.append(f"{symbol} is held")
    if any(o["symbol"] == symbol for o in await client.open_orders_answered()):
        bad.append(f"{symbol} has orders working")  # ``flat`` would cancel them
    quote = await client.quote(symbol) or {}
    if not quote.get("live") or not 5 <= (quote.get("bid") or 0) <= 100:
        bad.append(f"{symbol} has no live price between $5 and $100")
    return bad


async def flat(report: Report, client: BackendClient, symbol: str) -> None:
    """Close what is left and cancel this test's orders, then look."""

    async def left() -> tuple[float, list]:
        held = ((await client.positions_or_none() or {}).get(symbol) or {}).get("position") or 0
        return held, [o for o in await client.open_orders_answered() if o["symbol"] == symbol]

    held, rows = await left()
    if held:
        await client.close_symbol(symbol)
    for o in rows if not held else (await left())[1]:
        await client.cancel(o["orderId"])
    for _ in range(10):
        await asyncio.sleep(1)
        held, rows = await left()
        if not held and not rows:
            break
    report(
        not held and not rows, "left flat, no order working", f"{held:g} shares, {len(rows)} orders"
    )
