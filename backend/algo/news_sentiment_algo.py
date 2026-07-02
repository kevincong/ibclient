"""News / quarterly-report sentiment algo.

Trades fresh, materially bullish news — earnings beats, raised guidance,
upgrades, record results — on a watchlist of liquid names. Earnings and
quarterly reports land after the close or before the open, so this algo is
built to trade the pre-market and after-hours sessions (and overnight where
permitted), not just RTH.

Signal
------
Each poll it pulls the newest IBKR headlines per symbol (``/news/headlines``)
and scores them with an earnings-aware lexicon (``score_sentiment``). A headline
we have never seen before with a score at or above ``ENTER_SCORE`` opens a long;
report-related wording (earnings/guidance/EPS/revenue) is weighted heavier
because those are the catalysts that actually move price. On startup every
headline already on the wire is marked seen, so the algo only ever reacts to
news that breaks while it is running.

Exit — trailing stop that only arms once $3/share is banked
-----------------------------------------------------------
Downside before the trade works is capped by a software stop
(``STOP_LOSS_PCT``). The trailing stop is deliberately withheld until the
position is up ``PROFIT_LOCK_DOLLARS`` ($3) per share; only then is a trailing
stop armed, and its floor is pinned at ``entry + $3`` so the trail can ratchet
up but never surrenders the locked-in gain. In RTH that trailing stop is a real
broker TRAIL order (survives a process death); outside RTH — where native stops
do not execute — the same trail is managed in-loop and exits via a
session-appropriate marketable limit.

Like the other algos this process does NOT open its own IBKR connection. It
drives the always-running FastAPI backend (single IB session) over HTTP.

Run (backend must be up):
    python backend/algo/news_sentiment_algo.py
"""

import asyncio
import os
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Optional

from algo_common import BACKEND_URL, BackendClient, make_logger, now_ny, NY

# Watchlist: liquid, heavily-covered names that generate tradable news.
SYMBOLS = [
    s.strip().upper()
    for s in os.environ.get(
        "NEWS_SYMBOLS", "AAPL,MSFT,NVDA,AMZN,META,TSLA,GOOGL,AMD"
    ).split(",")
    if s.strip()
]

# Cadence
CYCLE_SECONDS = 20          # position monitoring / trailing runs every cycle
NEWS_POLL_SECONDS = 60      # headlines are heavier; poll them less often
HEADLINES_PER_SYMBOL = 10
LOOKBACK_MINUTES = 180      # ignore headlines older than this (best-effort time gate)

# Signal thresholds (see score_sentiment)
ENTER_SCORE = 2             # net bullish score to open a long
NEG_EXIT_SCORE = -2         # fresh strongly-bearish news forces an exit

# Sizing / risk
TARGET_NOTIONAL = 1000.0
STOP_LOSS_PCT = 0.03        # software downside stop until $3/share is banked
PROFIT_LOCK_DOLLARS = 3.0   # arm the trailing stop only after this $/share gain
TRAIL_PCT = 3.0             # trailing width (percent of price) once armed
COOLDOWN_MINUTES = 30       # block re-entry on the same symbol after an exit

# Execution
LIMIT_SLIPPAGE_PCT = 0.005  # fallback marketable-limit buffer (no bid/ask)
QUOTE_BUFFER_PCT = 0.001    # cross the touch by this much
MAX_SPREAD_PCT = 0.004      # skip NEW entries when the book is wider than this

# Sessions (US Eastern)
RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)
EXT_PRE_OPEN = time(4, 0)
EXT_POST_CLOSE = time(20, 0)
OVERNIGHT_VENUE = "OVERNIGHT"

# --- earnings-aware sentiment lexicon --------------------------------------
# Weighted phrases. Report-related terms bump a headline's weight because
# earnings/guidance are the catalysts worth trading.
BULLISH = {
    "beats": 2, "beat estimates": 3, "tops estimates": 3, "tops expectations": 3,
    "better-than-expected": 3, "better than expected": 3, "exceeds": 2,
    "exceeded": 2, "raises guidance": 3, "raises outlook": 3, "raises forecast": 3,
    "boosts outlook": 3, "lifts guidance": 3, "record revenue": 3,
    "record profit": 3, "record quarter": 3, "blowout": 3, "surges": 2,
    "soars": 2, "jumps": 2, "rallies": 1, "upgrade": 2, "upgraded": 2,
    "buyback": 2, "share repurchase": 2, "dividend increase": 2, "raises dividend": 2,
    "strong demand": 2, "outperform": 2, "profit rises": 2, "revenue jumps": 2,
}
BEARISH = {
    "misses": -2, "missed estimates": -3, "falls short": -3, "below estimates": -3,
    "worse-than-expected": -3, "worse than expected": -3, "cuts guidance": -3,
    "lowers guidance": -3, "cuts outlook": -3, "lowers outlook": -3,
    "slashes forecast": -3, "profit warning": -3, "warns": -2, "downgrade": -2,
    "downgraded": -2, "plunges": -2, "slumps": -2, "tumbles": -2, "sinks": -2,
    "disappointing": -2, "weak demand": -2, "layoffs": -2, "recall": -2,
    "investigation": -2, "sec probe": -3, "lawsuit": -1, "fraud": -3,
    "revenue falls": -2, "profit falls": -2, "guidance cut": -3,
}
REPORT_TERMS = (
    "earnings", "quarterly", "quarter", "q1", "q2", "q3", "q4", "results",
    "revenue", "eps", "guidance", "outlook", "forecast",
)


def score_sentiment(headline: str) -> tuple[int, bool]:
    """Return (net_score, is_report_related) for a headline.

    Report-related headlines have their net score amplified (×1.5, rounded away
    from zero) so an earnings beat outranks a generic "shares rally" blurb.
    """
    text = headline.lower()
    score = 0
    for phrase, weight in BULLISH.items():
        if phrase in text:
            score += weight
    for phrase, weight in BEARISH.items():
        if phrase in text:
            score += weight
    report = any(term in text for term in REPORT_TERMS)
    if report and score:
        score = int(score * 1.5) if score > 0 else -int(-score * 1.5)
    return score, report


log = make_logger("news_sentiment", time_fmt="%m-%d %H:%M:%S")


@dataclass
class ActivePosition:
    symbol: str
    shares: int
    entry_price: float
    entry_time: datetime
    last_market_price: float = 0.0
    high_water: float = 0.0
    profit_locked: bool = False
    broker_trail_id: Optional[int] = None
    trigger_headline: str = ""

    @property
    def floor(self) -> float:
        """Trailing-stop floor: never below the $3 lock, ratchets with the high."""
        locked = self.entry_price + PROFIT_LOCK_DOLLARS
        trailed = self.high_water * (1 - TRAIL_PCT / 100.0)
        return max(locked, trailed)


class NewsSentimentAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log)
        self.active: dict[str, ActivePosition] = {}
        self.seen: dict[str, set[str]] = {s: set() for s in SYMBOLS}
        self.cooldown_until: dict[str, datetime] = {}
        self._last_news_poll: Optional[datetime] = None
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- sessions ---

    def _session(self) -> str:
        """RTH | EXT | OVERNIGHT | CLOSED for the current NY time."""
        now = now_ny()
        wd = now.weekday()
        t = now.time()
        if wd == 5:
            return "CLOSED"
        if wd == 6:
            return "OVERNIGHT" if t >= EXT_POST_CLOSE else "CLOSED"
        if RTH_OPEN <= t < RTH_CLOSE:
            return "RTH"
        if EXT_PRE_OPEN <= t < RTH_OPEN:
            return "EXT"
        if RTH_CLOSE <= t < EXT_POST_CLOSE:
            return "EXT"
        if t >= EXT_POST_CLOSE:
            return "CLOSED" if wd == 4 else "OVERNIGHT"
        return "OVERNIGHT"

    @staticmethod
    def _order_flags(session: str) -> dict:
        if session == "RTH":
            return {"outside_rth": False, "tif": "DAY", "exchange": "SMART"}
        if session == "EXT":
            return {"outside_rth": True, "tif": "DAY", "exchange": "SMART"}
        return {"outside_rth": True, "tif": "DAY", "exchange": OVERNIGHT_VENUE}

    # --- news freshness ---

    def _is_fresh(self, item: dict) -> bool:
        """Unseen-during-this-run headlines are fresh; apply a best-effort age gate."""
        ts = item.get("time", "")
        try:
            dt = datetime.fromisoformat(ts.split(".")[0].strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=NY)
            return (now_ny() - dt) <= timedelta(minutes=LOOKBACK_MINUTES)
        except Exception:
            # Unparseable timestamp: rely on the seen-set (we only reach here for
            # a headline that appeared after startup), so treat it as fresh.
            return True

    async def _baseline_seen(self) -> None:
        """Mark all currently-published headlines as seen so we only ever act on
        news that breaks while the algo is running."""
        for symbol in SYMBOLS:
            headlines = await self.backend.news_headlines(
                symbol, total_results=HEADLINES_PER_SYMBOL
            )
            for h in headlines:
                self.seen[symbol].add(h.get("articleId", ""))
            if headlines:
                log(f"[{symbol}] baseline: {len(headlines)} existing headline(s) marked seen")

    async def _poll_symbol_news(self, symbol: str) -> tuple[int, str]:
        """Return the strongest fresh net score for a symbol and its headline.

        Records every headline as seen so it fires only once.
        """
        headlines = await self.backend.news_headlines(
            symbol, total_results=HEADLINES_PER_SYMBOL
        )
        best_score = 0
        best_headline = ""
        for h in headlines:
            article_id = h.get("articleId", "")
            headline = h.get("headline", "")
            if article_id in self.seen[symbol]:
                continue
            self.seen[symbol].add(article_id)
            if not self._is_fresh(h):
                continue
            score, report = score_sentiment(headline)
            if score == 0:
                continue
            log(f"[{symbol}] news ({'report' if report else 'general'}) "
                f"score={score:+d}: {headline[:110]}")
            if abs(score) > abs(best_score):
                best_score = score
                best_headline = headline
        return best_score, best_headline

    # --- cooldown ---

    def _in_cooldown(self, symbol: str) -> bool:
        until = self.cooldown_until.get(symbol)
        return until is not None and now_ny() < until

    def _start_cooldown(self, symbol: str) -> None:
        self.cooldown_until[symbol] = now_ny() + timedelta(minutes=COOLDOWN_MINUTES)

    # --- pricing / orders ---

    async def _price(self, symbol: str) -> Optional[float]:
        price = await self.backend.price(symbol)
        return price if price else None

    async def _marketable_limit(self, symbol: str, action: str, session: str,
                                quote: Optional[dict] = None) -> Optional[float]:
        quote = quote or await self.backend.quote(symbol)
        bid = quote.get("bid") if quote else None
        ask = quote.get("ask") if quote else None
        if action == "BUY" and ask:
            return round(ask * (1 + QUOTE_BUFFER_PCT), 2)
        if action == "SELL" and bid:
            return round(bid * (1 - QUOTE_BUFFER_PCT), 2)
        price = await self._price(symbol)
        if price is None:
            return None
        slip = LIMIT_SLIPPAGE_PCT if action == "BUY" else -LIMIT_SLIPPAGE_PCT
        return round(price * (1 + slip), 2)

    # --- entries ---

    async def _enter(self, symbol: str, session: str, score: int, headline: str) -> None:
        quote = await self.backend.quote(symbol)
        spread = quote.get("spread_pct") if quote else None
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(f"[{symbol}] entry skipped: spread {spread*100:.2f}% > {MAX_SPREAD_PCT*100:.2f}%")
            return
        limit_price = await self._marketable_limit(symbol, "BUY", session, quote=quote)
        if limit_price is None:
            log(f"[{symbol}] entry skipped: no price")
            return
        shares = int(TARGET_NOTIONAL // limit_price)
        if shares < 1:
            log(f"[{symbol}] notional too small for 1 share @ {limit_price:.2f}")
            return

        log(f"[{symbol}] NEWS BUY {shares} @ {limit_price:.2f} (score {score:+d}, {session})")
        result = await self.backend.place_limit(
            symbol, "BUY", shares, limit_price, **self._order_flags(session)
        )
        if result is None:
            return
        filled = int(result.get("filled") or 0)
        order_id = result.get("orderId")
        if filled < shares:
            await self.backend.cancel(order_id)  # never leave a resting orphan
        if filled <= 0:
            log(f"[{symbol}] entry did not fill ({result.get('status')})")
            return
        fill_price = float(result.get("avgFillPrice") or limit_price)
        self.active[symbol] = ActivePosition(
            symbol=symbol,
            shares=filled,
            entry_price=fill_price,
            entry_time=now_ny(),
            last_market_price=fill_price,
            high_water=fill_price,
            trigger_headline=headline,
        )
        log(f"[{symbol}] filled {filled} @ {fill_price:.2f} | "
            f"soft stop @ {fill_price*(1-STOP_LOSS_PCT):.2f}, trail arms at "
            f"+${PROFIT_LOCK_DOLLARS:.0f} ({fill_price+PROFIT_LOCK_DOLLARS:.2f})")

    # --- position management ---

    async def _monitor(self) -> None:
        if not self.active:
            return
        positions = await self.backend.positions()
        session = self._session()
        for symbol, pos in list(self.active.items()):
            port = positions.get(symbol)
            if port is None or (port.get("position") or 0) == 0:
                await self._finalize_exit(symbol, pos, "closed externally")
                continue
            price = float(port.get("marketPrice") or 0.0) or await self._price(symbol) or 0.0
            if price <= 0:
                continue
            pos.last_market_price = price
            pos.high_water = max(pos.high_water, price)

            if not pos.profit_locked and price - pos.entry_price >= PROFIT_LOCK_DOLLARS:
                pos.profit_locked = True
                log(f"[{symbol}] +${price-pos.entry_price:.2f}/sh -> trailing armed, "
                    f"${PROFIT_LOCK_DOLLARS:.0f} locked (floor {pos.floor:.2f})")

            if pos.profit_locked:
                await self._manage_trailing(pos, session, price)
            else:
                # Downside protection before any profit is banked (software stop —
                # works in every session; native stops don't fill outside RTH).
                if price <= pos.entry_price * (1 - STOP_LOSS_PCT):
                    await self._exit(pos, session, "stop-loss")

    async def _manage_trailing(self, pos: ActivePosition, session: str, price: float) -> None:
        floor = pos.floor
        if session == "RTH":
            # Real broker TRAIL order: place once, let the broker ratchet it.
            if pos.broker_trail_id is None:
                trail_id = await self.backend.place_trailing(
                    pos.symbol, pos.shares, round(TRAIL_PCT, 2), stop_price=round(floor, 2)
                )
                if trail_id is not None:
                    pos.broker_trail_id = trail_id
                    log(f"[{pos.symbol}] broker trailing stop {TRAIL_PCT:.1f}% "
                        f"placed, floor {floor:.2f}")
                else:  # placement failed — fall back to a software exit this tick
                    if price <= floor:
                        await self._exit(pos, session, "trailing (broker place failed)")
            return
        # Outside RTH the broker TRAIL won't execute: cancel it and trail in-loop.
        if pos.broker_trail_id is not None:
            await self.backend.cancel(pos.broker_trail_id)
            pos.broker_trail_id = None
            log(f"[{pos.symbol}] left RTH -> managing trailing stop in software")
        if price <= floor:
            await self._exit(pos, session, "trailing")

    async def _exit(self, pos: ActivePosition, session: str, reason: str) -> None:
        if pos.broker_trail_id is not None:
            await self.backend.cancel(pos.broker_trail_id)
            pos.broker_trail_id = None
        limit_price = await self._marketable_limit(pos.symbol, "SELL", session)
        if limit_price is None:
            log(f"[{pos.symbol}] exit deferred: no price ({reason})")
            return
        result = await self.backend.place_limit(
            pos.symbol, "SELL", pos.shares, limit_price, **self._order_flags(session)
        )
        filled = int(result.get("filled") or 0) if result else 0
        if filled < pos.shares:
            await self.backend.cancel(result.get("orderId") if result else None)
        if filled <= 0:
            log(f"[{pos.symbol}] exit unfilled ({reason}); will retry next tick")
            return
        exit_price = float(result.get("avgFillPrice") or limit_price)
        await self._finalize_exit(pos.symbol, pos, reason, exit_price)

    async def _finalize_exit(self, symbol: str, pos: ActivePosition, reason: str,
                             exit_price: Optional[float] = None) -> None:
        if pos.broker_trail_id is not None:
            await self.backend.cancel(pos.broker_trail_id)
        price = exit_price if exit_price is not None else (pos.last_market_price or pos.entry_price)
        pnl = (price - pos.entry_price) * pos.shares
        log(f"[{symbol}] exited ~@ {price:.2f} pnl={pnl:+.2f} ({reason})")
        self.active.pop(symbol, None)
        self._start_cooldown(symbol)

    # --- startup reconciliation ---

    async def _reconcile(self) -> None:
        """Adopt existing longs in our universe so a restart doesn't double-buy."""
        positions = await self.backend.positions()
        for symbol, item in positions.items():
            if symbol not in SYMBOLS or (item.get("position") or 0) <= 0:
                continue
            shares = int(item["position"])
            entry = float(item.get("avgCost") or item.get("marketPrice") or 0.0)
            if entry <= 0:
                continue
            mkt = float(item.get("marketPrice") or entry)
            self.active[symbol] = ActivePosition(
                symbol=symbol,
                shares=shares,
                entry_price=entry,
                entry_time=now_ny(),
                last_market_price=mkt,
                high_water=max(entry, mkt),
                profit_locked=(mkt - entry) >= PROFIT_LOCK_DOLLARS,
            )
            log(f"[{symbol}] adopted {shares} @ {entry:.2f} (mkt {mkt:.2f})")

    # --- main loop ---

    async def _cycle(self) -> None:
        session = self._session()
        if session == "CLOSED":
            return

        # Position management runs every cycle so the trailing stop stays tight.
        await self._monitor()

        # News polling is throttled — the feed is heavier and breaks slowly.
        now = now_ny()
        if self._last_news_poll and (now - self._last_news_poll).total_seconds() < NEWS_POLL_SECONDS:
            return
        self._last_news_poll = now

        held = {s for s, p in (await self.backend.positions()).items() if (p.get("position") or 0) != 0}
        for symbol in SYMBOLS:
            try:
                score, headline = await self._poll_symbol_news(symbol)
            except Exception as e:
                log(f"[{symbol}] news poll error: {e}")
                continue

            # Negative-news guard: strongly bearish fresh news dumps a holding now.
            if symbol in self.active and score <= NEG_EXIT_SCORE:
                log(f"[{symbol}] bearish news (score {score:+d}) -> exiting")
                await self._exit(self.active[symbol], session, "bearish news")
                continue

            if score < ENTER_SCORE:
                continue
            if symbol in self.active or symbol in held:
                continue
            if self._in_cooldown(symbol):
                log(f"[{symbol}] bullish news but in cooldown; skip")
                continue
            await self._enter(symbol, session, score, headline)

    async def run(self) -> None:
        await self._reconcile()
        await self._baseline_seen()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | symbols={','.join(SYMBOLS)} "
            f"notional=${TARGET_NOTIONAL:.0f} enter@score>={ENTER_SCORE} "
            f"stop={STOP_LOSS_PCT*100:.1f}% lock=${PROFIT_LOCK_DOLLARS:.0f} trail={TRAIL_PCT:.1f}%"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    algo = NewsSentimentAlgo()

    async def runner():
        try:
            await algo.run()
        finally:
            await algo.close()

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        log("stopping (keyboard interrupt)")


if __name__ == "__main__":
    main()
