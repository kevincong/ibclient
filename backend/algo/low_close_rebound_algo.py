"""Low-close rebound: the morning after the whole market closed on its low in nervous times, buy the
large stocks that move most with it, for one night.

The signal, from the session before: SPY closed in the lowest quarter of its regular-session range
(LOW_PART) and VIX closed at 20 or more (VIX_MIN). Then, at 10:00, the PLACES stocks of SYMBOLS with the
highest beta to SPY over 60 sessions are bought, $NOTIONAL each, and sold from the next session's 9:30.
A new signal that day is a new purchase at 10:00.

Why somebody loses this money: funds that must sell push the market into its close and pay for speed, most
of all in the jumpiest stocks. By the next morning that selling is over; whoever carries those stocks
through the following night is paid for it. Buying the same afternoon loses: the selling runs into the bell.

No stop by design: a stop of 3% halved the gain on 2007-19, and a night's gap goes through any stop. The
size is the risk control: the worst night of 2022-26 lost about 7.5% of the money in use. Evidence and
doubts: backend/algo/README.md.

No state file: which stocks were bought today is read from the day's own fills, the positions are the
ledger's, and the plan comes from daily bars that don't change during the day, so a restart decides the same.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP.

Run (backend must be up):
    python backend/algo/low_close_rebound_algo.py
"""

import asyncio
import itertools
import os
from datetime import date, time, timedelta

from utils import (
    BACKEND_URL,
    BackendClient,
    algo_ref,
    fills,
    is_rth,
    is_trading_day,
    make_logger,
    now_ny,
    order_flags,
    run_algo,
    session,
)

ORDER_REF = algo_ref("low_close_rebound")
SYMBOLS = [
    s.strip().upper()
    for s in os.environ.get(
        "LCR_SYMBOLS",
        "AAPL,AMAT,AMD,AMZN,BA,CAT,CSCO,DE,DIS,FDX,GE,GOOGL,HON,IBM,INTC,MSFT,MU,NVDA,ORCL,QCOM,T,TXN,UNP,UPS,VZ",
    ).split(",")
    if s.strip()
]
PLACES = int(os.environ.get("LCR_PLACES", "5"))
NOTIONAL = float(os.environ.get("LCR_NOTIONAL", "2000"))

MARKET = "SPY"  # read only, never traded here
LOW_PART = 0.25  # of the day's range, from its low
VIX_MIN = 20.0
BETA_DAYS = 60  # sessions, up to and with yesterday's
MIN_RETURNS = 40  # of them, known for a stock
LOOKBACK_DURATION = "4 M"  # 61 closes and some to spare

CYCLE_SECONDS = 15
PLAN_AT = time(9, 40)  # the ranking needs a read per stock: made before it is needed
BUY_FROM, BUY_UNTIL = time(10, 0), time(10, 30)
ALL_UNTIL = time(
    10, 5
)  # until then every stock must have been read, from then on SHARE_READ of them
SHARE_READ = 0.8
QUOTE_BUFFER_PCT = 0.0005  # cross the touch by 0.05%
MAX_SPREAD_PCT = 0.003  # no purchase into a wider book; sales never wait for the spread

# Dated lines: it holds overnight, so a time-only stamp could be read as another day's.
log = make_logger("low_close_rebound", time_fmt="%m-%d %H:%M:%S")


def sessions_before(day: date, count: int) -> list[str]:
    """The ``count`` trading days before ``day``, oldest first."""
    out: list[str] = []
    while len(out) < count:
        day -= timedelta(days=1)
        if is_trading_day(day):
            out.append(day.isoformat())
    return out[::-1]


def by_day(bars: list[dict]) -> dict[str, dict]:
    return {str(b["date"])[:10]: b for b in bars if b.get("close")}


def place_in_range(bar: dict | None) -> float | None:
    """Where the day's close sits between its low (0) and its high (1)."""
    if not bar or not bar.get("high") or not bar.get("low") or bar["high"] <= bar["low"]:
        return None
    return (bar["close"] - bar["low"]) / (bar["high"] - bar["low"])


def beta(stock: dict[str, dict], market: dict[str, dict], days: list[str]) -> float | None:
    """Slope of the stock's daily returns on the market's over ``days`` (the first only gives the close
    before); None without the last day's close or with fewer than MIN_RETURNS returns."""
    if days[-1] not in stock:
        return None
    pairs = [
        (market[b]["close"] / market[a]["close"] - 1, (stock.get(a), stock.get(b)))
        for a, b in itertools.pairwise(days)
        if a in market and b in market
    ]
    mean = sum(m for m, _ in pairs) / len(pairs) if pairs else 0.0
    spread = sum((m - mean) ** 2 for m, _ in pairs)
    known = [(m, y["close"] / x["close"] - 1) for m, (x, y) in pairs if x and y]
    if len(known) < MIN_RETURNS or spread <= 0:
        return None
    return sum((m - mean) * r for m, r in known) / spread


class LowCloseReboundAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="low_close_rebound")
        self._plan: tuple[date, list[str]] | None = None  # the day and what it buys, best first
        self._bars: tuple[date | None, dict[str, dict]] = (None, {})  # today's reads of daily bars
        self._bought: tuple[date | None, set[str]] = (None, set())  # today's purchases, when known
        self._said: tuple[date | None, set[str]] = (None, set())  # to log a reason once a day
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- the day's plan ---

    async def _signal(self, today: date) -> bool | None:
        """Did the session before today end on its low with VIX high? None: not known yet."""
        yesterday = sessions_before(today, 1)[0]
        spy = by_day(await self.backend.history(MARKET, "1 day", LOOKBACK_DURATION, use_rth=True))
        vix = by_day(await self.backend.history("VIX", "1 day", "1 M", use_rth=True, index="CBOE"))
        place = place_in_range(spy.get(yesterday))
        if place is None or yesterday not in vix:
            return None
        fear = vix[yesterday]["close"]
        yes = place < LOW_PART and fear >= VIX_MIN
        self._say(
            f"{MARKET} closed {yesterday} at {place:.0%} of its range, VIX {fear:.2f}: "
            + ("signal" if yes else "no trade today")
        )
        return yes

    async def _ranked(self, today: date) -> list[str] | None:
        """The PLACES stocks with the highest beta; None when too few could be read."""
        days = sessions_before(today, BETA_DAYS + 1)
        market = by_day(
            await self.backend.history(MARKET, "1 day", LOOKBACK_DURATION, use_rth=True)
        )
        if self._bars[0] != today:
            self._bars = (today, {})
        read = self._bars[1]
        for symbol in SYMBOLS:
            if symbol not in read:
                bars = by_day(
                    await self.backend.history(symbol, "1 day", LOOKBACK_DURATION, use_rth=True)
                )
                if days[-1] in bars:  # else asked again: the next best isn't the best
                    read[symbol] = bars
        betas = {s: b for s in read if (b := beta(read[s], market, days)) is not None}
        enough = len(SYMBOLS) * (1.0 if now_ny().time() < ALL_UNTIL else SHARE_READ)
        if len(read) < enough or len(betas) < PLACES:
            missing = ",".join(s for s in SYMBOLS if s not in read)
            self._say(f"daily bars missing ({missing or 'too short'}): asked again")
            return None
        best = sorted(betas, key=lambda s: (-betas[s], SYMBOLS.index(s)))[:PLACES]
        log("buys at 10:00: " + ", ".join(f"{s} (beta {betas[s]:.2f})" for s in best))
        return best

    async def _make_plan(self, today: date) -> list[str] | None:
        if self._plan and self._plan[0] == today:
            return self._plan[1]
        yes = await self._signal(today)
        if yes is None:
            self._say(f"yesterday's {MARKET} or VIX bar isn't there yet: asked again")
            return None
        best = await self._ranked(today) if yes else []
        if best is None:
            return None
        self._plan = (today, best)
        return best

    def _say(self, what: str) -> None:
        """Log a reason once a day, not every 15 seconds."""
        today = now_ny().date()
        if self._said[0] != today:
            self._said = (today, set())
        if what not in self._said[1]:
            self._said[1].add(what)
            log(what)

    # --- orders ---

    async def _bought_today(self) -> set[str] | None:
        """What this algo has bought today: its own memory and the day's fills, which a restart still
        has; None when they can't be read."""
        now = now_ny()
        if self._bought[0] != now.date():
            self._bought = (now.date(), set())
        execs = await self.backend.executions()
        if execs is None:
            return None
        self._bought[1].update(fills.traded_today(execs, ORDER_REF, now, "BOT"))
        return self._bought[1]

    async def _price(self, symbol: str, action: str) -> float | None:
        quote = await self.backend.quote(symbol) or {}
        spread = quote.get("spread_pct")
        if action == "BUY" and spread is not None and spread > MAX_SPREAD_PCT:
            self._say(f"[{symbol}] waits: spread {spread:.2%} > {MAX_SPREAD_PCT:.2%}")
            return None
        touch = quote.get("ask") if action == "BUY" else quote.get("bid")
        if not touch:
            return None
        return round(touch * (1 + (QUOTE_BUFFER_PCT if action == "BUY" else -QUOTE_BUFFER_PCT)), 2)

    async def _sell(self, symbol: str, shares: int, why: str) -> bool:
        price = await self._price(symbol, "SELL")
        if price is None:
            return False
        flags = order_flags(session(now_ny()))
        result = await self.backend.fill_limit(symbol, "SELL", shares, price, **flags)
        filled = int(result.get("filled") or 0) if result else 0
        if filled < shares:
            log(f"[{symbol}] exit partial/unfilled {filled}/{shares}; retrying next cycle")
            return False
        net = await fills.read_order_realized(
            self.backend.executions, result.get("orderId"), shares
        )
        got = float(result.get("avgFillPrice") or price)
        realized = f"realized={net:+.2f} net" if net is not None else "realized unknown yet"
        log(f"[{symbol}] SOLD {shares} @ {got:.2f} {realized} ({why})")
        return True

    async def _buy(self, symbol: str) -> None:
        price = await self._price(symbol, "BUY")
        if price is None:
            return
        shares = int(NOTIONAL // price)
        if shares < 1:
            self._say(f"[{symbol}] ${NOTIONAL:.0f} buys < 1 share @ {price:.2f}")
            return
        result = await self.backend.fill_limit(symbol, "BUY", shares, price)
        filled = int(result.get("filled") or 0) if result else 0
        if filled <= 0:
            log(f"[{symbol}] entry did not fill; retrying next cycle")
            return
        self._bought[1].add(symbol)
        got = float(result.get("avgFillPrice") or price)
        log(f"[{symbol}] BOUGHT {filled} @ {got:.2f}")

    # --- main loop ---

    async def _cycle(self) -> None:
        now = now_ny()
        if not is_rth(now):
            return
        owned = await self.backend.owned_positions()
        bought = await self._bought_today()
        if owned is None or bought is None:
            return  # unknown isn't flat: asked again next cycle
        held = {s: int(p.get("position") or 0) for s, p in owned.items()}
        held = {s: n for s, n in held.items() if n > 0}
        for symbol, shares in held.items():
            if symbol not in bought:  # from an earlier day: its night is over
                await self._sell(symbol, shares, "next open")
        if not PLAN_AT <= now.time() < BUY_UNTIL:
            return
        plan = await self._make_plan(now.date())
        if not plan or now.time() < BUY_FROM or not await self.backend.market_data_live():
            return
        for symbol in plan:
            # still held from yesterday (its sale didn't fill): not on top of it
            if symbol not in bought and symbol not in held:
                await self._buy(symbol)

    async def flatten_owned(self) -> None:
        """Asked for by hand: at any hour and at any spread."""
        for symbol, pos in (await self.backend.owned_positions() or {}).items():
            if (shares := int(pos.get("position") or 0)) > 0:
                await self._sell(symbol, shares, "flatten")

    async def run(self) -> None:
        for symbol, pos in (await self.backend.owned_positions_answered()).items():
            log(f"holds {symbol} x{int(pos.get('position') or 0)} from before")
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | symbols={','.join(SYMBOLS)} | after a day {MARKET} closed in "
            f"the low {LOW_PART:.0%} of its range with VIX >= {VIX_MIN:g}: the {PLACES} highest betas, "
            f"${NOTIONAL:.0f} each, {BUY_FROM:%H:%M} to the next open"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    run_algo(LowCloseReboundAlgo(), log)


if __name__ == "__main__":
    main()
