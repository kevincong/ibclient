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
from datetime import UTC, datetime, timedelta

from utils import (
    BACKEND_URL,
    BackendClient,
    algo_ref,
    fills,
    is_trail,
    make_logger,
    now_ny,
    order_flags,
    order_work,
    run_algo,
)
from utils import session as market_session

# Watchlist: liquid, heavily-covered names that generate tradable news.
SYMBOLS = [
    s.strip().upper()
    for s in os.environ.get("NEWS_SYMBOLS", "AAPL,MSFT,NVDA,AMZN,META,TSLA,GOOGL,AMD").split(",")
    if s.strip()
]

# Sessions in which a bullish headline may open a position (exits and the
# bearish-news guard work in every session). Backtests (2026-11-23, Jun-Aug)
# lost on EXT entries: NEWS_SESSIONS=RTH restricts them.
ENTRY_SESSIONS = {
    s.strip().upper()
    for s in os.environ.get("NEWS_SESSIONS", "RTH,EXT,OVERNIGHT").split(",")
    if s.strip()
}

# Relevance: IB files peer and market stories under a symbol ("HPE Stock
# Rises 9.2%" under MSFT). With REQUIRE_NAME a headline counts only if it
# names the company: its ticker or an alias, whole word, any case.
REQUIRE_NAME = False
ALIASES = {
    "AAPL": ("Apple",),
    "MSFT": ("Microsoft",),
    "NVDA": ("Nvidia",),
    "AMZN": ("Amazon",),
    "META": ("Meta", "Facebook", "Instagram"),
    "TSLA": ("Tesla",),
    "GOOGL": ("Google", "Alphabet"),
    "GOOG": ("Google", "Alphabet"),
    "AMD": ("Advanced Micro",),
}
# Story dedupe: a headline sharing at least this share of its words (Jaccard)
# with one already scored for the symbol in the last DEDUPE_HOURS is a rewrite
# of the same story ("Marvell Stock Soars 24%..." then "...Soars 21%...") and
# is skipped. 0 = off.
DEDUPE_JACCARD = 0.0
DEDUPE_HOURS = 24

# Cadence
CYCLE_SECONDS = 20  # position monitoring / trailing runs every cycle
NEWS_POLL_SECONDS = 60  # headlines are heavier; poll them less often
HEADLINES_PER_SYMBOL = 10
LOOKBACK_MINUTES = 180  # ignore headlines older than this (best-effort time gate)

# Signal thresholds (see score_sentiment)
ENTER_SCORE = 2  # net bullish score to open a long
NEG_EXIT_SCORE = -2  # fresh strongly-bearish news forces an exit

# Sizing / risk
TARGET_NOTIONAL = 1000.0
STOP_LOSS_PCT = 0.03  # software downside stop until $3/share is banked
PROFIT_LOCK_DOLLARS = 3.0  # arm the trailing stop only after this $/share gain
TRAIL_PCT = 3.0  # trailing width (percent of price) once armed
COOLDOWN_MINUTES = 30  # block re-entry on the same symbol after an exit

# Execution
LIMIT_SLIPPAGE_PCT = 0.005  # fallback marketable-limit buffer (no bid/ask)
QUOTE_BUFFER_PCT = 0.001  # cross the touch by this much
MAX_SPREAD_PCT = 0.004  # skip NEW entries when the book is wider than this

# Sessions (US Eastern)

# --- earnings-aware sentiment lexicon --------------------------------------
# Weighted phrases. Report-related terms bump a headline's weight because
# earnings/guidance are the catalysts worth trading.
BULLISH = {
    "beats": 2,
    "beat estimates": 3,
    "tops estimates": 3,
    "tops expectations": 3,
    "better-than-expected": 3,
    "better than expected": 3,
    "exceeds": 2,
    "exceeded": 2,
    "raises guidance": 3,
    "raises outlook": 3,
    "raises forecast": 3,
    "boosts outlook": 3,
    "lifts guidance": 3,
    "record revenue": 3,
    "record profit": 3,
    "record quarter": 3,
    "blowout": 3,
    "surges": 2,
    "soars": 2,
    "jumps": 2,
    "rallies": 1,
    "upgrade": 2,
    "upgraded": 2,
    "buyback": 2,
    "share repurchase": 2,
    "dividend increase": 2,
    "raises dividend": 2,
    "strong demand": 2,
    "outperform": 2,
    "profit rises": 2,
    "revenue jumps": 2,
}
BEARISH = {
    "misses": -2,
    "missed estimates": -3,
    "falls short": -3,
    "below estimates": -3,
    "worse-than-expected": -3,
    "worse than expected": -3,
    "cuts guidance": -3,
    "lowers guidance": -3,
    "cuts outlook": -3,
    "lowers outlook": -3,
    "slashes forecast": -3,
    "profit warning": -3,
    "warns": -2,
    "downgrade": -2,
    "downgraded": -2,
    "plunges": -2,
    "slumps": -2,
    "tumbles": -2,
    "sinks": -2,
    "disappointing": -2,
    "weak demand": -2,
    "layoffs": -2,
    "recall": -2,
    "investigation": -2,
    "sec probe": -3,
    "lawsuit": -1,
    "fraud": -3,
    "revenue falls": -2,
    "profit falls": -2,
    "guidance cut": -3,
}
REPORT_TERMS = (
    "earnings",
    "quarterly",
    "quarter",
    "q1",
    "q2",
    "q3",
    "q4",
    "results",
    "revenue",
    "eps",
    "guidance",
    "outlook",
    "forecast",
)


def names_company(symbol: str, headline: str) -> bool:
    """Whether ``headline`` names ``symbol``'s company (ticker or alias)."""
    names = (symbol, *ALIASES.get(symbol, ()))
    pattern = r"\b(" + "|".join(re.escape(n) for n in names) + r")\b"
    return re.search(pattern, headline, re.IGNORECASE) is not None


def word_set(headline: str) -> frozenset[str]:
    """Lower-cased words of a headline, numbers dropped (rewrites change them)."""
    return frozenset(w for w in re.findall(r"[a-z][a-z']*", headline.lower()))


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    return len(a & b) / len(a | b) if a or b else 0.0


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
ORDER_REF = algo_ref("news_sentiment")  # BackendClient(owner="news_sentiment") tags our orders


@dataclass
class ActivePosition:
    symbol: str
    shares: int
    entry_price: float
    entry_time: datetime
    last_market_price: float = 0.0
    high_water: float = 0.0
    profit_locked: bool = False
    broker_trail_id: int | None = None
    pending_exit: str | None = None  # reason of an exit that hasn't fully filled yet

    @property
    def floor(self) -> float:
        """Trailing-stop floor: never below the $3 lock, ratchets with the high."""
        locked = self.entry_price + PROFIT_LOCK_DOLLARS
        trailed = self.high_water * (1 - TRAIL_PCT / 100.0)
        return max(locked, trailed)


class NewsSentimentAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="news_sentiment")
        self.active: dict[str, ActivePosition] = {}
        self.seen: dict[str, set[str]] = {s: set() for s in SYMBOLS}
        # (when scored, word set) per symbol, for DEDUPE_JACCARD
        self.stories: dict[str, list[tuple[datetime, frozenset[str]]]] = {s: [] for s in SYMBOLS}
        self.cooldown_until: dict[str, datetime] = {}
        self._last_news_poll: datetime | None = None
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- news freshness ---

    def _is_fresh(self, item: dict) -> bool:
        """Unseen-during-this-run headlines are fresh; apply a best-effort age gate."""
        ts = item.get("time", "")
        try:
            dt = datetime.fromisoformat(ts.split(".")[0].strip())
            if dt.tzinfo is None:  # IB's headline times are UTC
                dt = dt.replace(tzinfo=UTC)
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

    async def _poll_symbol_news(self, symbol: str) -> int:
        """Return the strongest fresh net score among a symbol's headlines.

        Records every headline as seen so it fires only once.
        """
        headlines = await self.backend.news_headlines(symbol, total_results=HEADLINES_PER_SYMBOL)
        best_score = 0
        for h in headlines:
            article_id = h.get("articleId", "")
            headline = h.get("headline", "")
            if article_id in self.seen[symbol]:
                continue
            self.seen[symbol].add(article_id)
            if not self._is_fresh(h):
                continue
            if REQUIRE_NAME and not names_company(symbol, headline):
                continue
            score, report = score_sentiment(headline)
            if score == 0:
                continue
            if self._is_rewrite(symbol, headline):
                log(f"[{symbol}] same story again, skipped: {headline[:110]}")
                continue
            log(
                f"[{symbol}] news ({'report' if report else 'general'}) "
                f"score={score:+d}: {headline[:110]}"
            )
            if abs(score) > abs(best_score):
                best_score = score
        return best_score

    def _is_rewrite(self, symbol: str, headline: str) -> bool:
        """With DEDUPE_JACCARD on, whether ``headline`` retells a story scored
        for ``symbol`` in the last DEDUPE_HOURS; records it if not."""
        if DEDUPE_JACCARD <= 0:
            return False
        now, words = now_ny(), word_set(headline)
        recent = [
            (t, w)
            for t, w in self.stories[symbol]
            if (now - t).total_seconds() < DEDUPE_HOURS * 3600
        ]
        self.stories[symbol] = recent
        if any(jaccard(words, w) >= DEDUPE_JACCARD for _, w in recent):
            return True
        recent.append((now, words))
        return False

    # --- cooldown ---

    def _in_cooldown(self, symbol: str) -> bool:
        until = self.cooldown_until.get(symbol)
        return until is not None and now_ny() < until

    def _start_cooldown(self, symbol: str) -> None:
        self.cooldown_until[symbol] = now_ny() + timedelta(minutes=COOLDOWN_MINUTES)

    # --- pricing / orders ---

    async def _price(self, symbol: str) -> float | None:
        price = await self.backend.price(symbol)
        return price if price else None

    async def _marketable_limit(
        self, symbol: str, action: str, session: str, quote: dict | None = None
    ) -> float | None:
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

    @order_work
    async def _enter(self, symbol: str, session: str, score: int) -> None:
        if not await self.backend.market_data_live():
            return  # no new positions on delayed/frozen prices
        quote = await self.backend.quote(symbol)
        spread = quote.get("spread_pct") if quote else None
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(
                f"[{symbol}] entry skipped: spread {spread * 100:.2f}% > {MAX_SPREAD_PCT * 100:.2f}%"
            )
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
        result = await self.backend.fill_limit(
            symbol, "BUY", shares, limit_price, **order_flags(session)
        )
        if result is None:
            return
        filled = int(result.get("filled") or 0)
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
        )
        log(
            f"[{symbol}] filled {filled} @ {fill_price:.2f} | "
            f"soft stop @ {fill_price * (1 - STOP_LOSS_PCT):.2f}, trail arms at "
            f"+${PROFIT_LOCK_DOLLARS:.0f} ({fill_price + PROFIT_LOCK_DOLLARS:.2f})"
        )

    # --- position management ---

    async def _monitor(self) -> None:
        if not self.active:
            return
        # Its own shares only (the ledger): on a symbol others also hold, the account's position
        # would never show this algo's exit (a trail fill) and the position would stay managed.
        positions = await self.backend.owned_positions()
        if positions is None:
            return  # unknown isn't flat: try again next cycle
        session = market_session(now_ny())
        data_live = await self.backend.market_data_live()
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

            if not data_live:
                continue  # stale prices: keep levels, decide nothing until live again

            if pos.pending_exit:
                # An earlier exit left shares behind (unfilled or partial); keep
                # selling — one-shot triggers like bearish news won't re-fire.
                await self._exit(pos, session, pos.pending_exit)
                continue

            if not pos.profit_locked and price - pos.entry_price >= PROFIT_LOCK_DOLLARS:
                pos.profit_locked = True
                log(
                    f"[{symbol}] +${price - pos.entry_price:.2f}/sh -> trailing armed, "
                    f"${PROFIT_LOCK_DOLLARS:.0f} locked (floor {pos.floor:.2f})"
                )

            if pos.profit_locked:
                await self._manage_trailing(pos, session, price)
            else:
                # Downside protection before any profit is banked (software stop —
                # works in every session; native stops don't fill outside RTH).
                if price <= pos.entry_price * (1 - STOP_LOSS_PCT):
                    await self._exit(pos, session, "stop-loss")

    @order_work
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
                    log(
                        f"[{pos.symbol}] broker trailing stop {TRAIL_PCT:.1f}% "
                        f"placed, floor {floor:.2f}"
                    )
                else:  # placement failed — fall back to a software exit this tick
                    if price <= floor:
                        await self._exit(pos, session, "trailing (broker place failed)")
            return
        # Outside RTH the broker TRAIL won't execute: cancel it and trail in-loop.
        if pos.broker_trail_id is not None:
            if not await self._release_trail(pos):
                return
            log(f"[{pos.symbol}] left RTH -> managing trailing stop in software")
        if price <= floor:
            await self._exit(pos, session, "trailing")

    async def _release_trail(self, pos: ActivePosition) -> bool:
        """Cancel the broker trail before the software takes over or sells; True once IB
        confirmed it ended unfilled. Not confirmed: it may still be working, so nothing is sold
        this tick. Filled (all or part) before the cancel landed: selling pos.shares would open
        a short, so nothing is sold; what it sold is the trail order's own fill count, not the
        account's position (on a symbol others hold too, that would count their shares as ours):
        the ledger is capped at what is left, pos.shares becomes that (the trail is re-placed for
        it on the next RTH tick), and a flat position is booked from its fills by the next
        positions read. The trail's fills unreadable: its id is kept and the next tick asks again."""
        outcome = await self.backend.cancel_confirmed(pos.broker_trail_id, pos.symbol, pos.shares)
        if outcome == "done":
            pos.broker_trail_id = None
            return True
        if outcome == "unknown":
            log(
                f"[{pos.symbol}] trail {pos.broker_trail_id} cancel not confirmed: retried next tick"
            )
            return False
        trail = await self.backend.order(pos.broker_trail_id)
        if trail is None:
            log(
                f"[{pos.symbol}] trail {pos.broker_trail_id} filled; its fills unreadable: retried next tick"
            )
            return False
        sold = min(pos.shares, int(float(trail.get("filled") or 0)))
        left = pos.shares - sold
        pos.broker_trail_id = None
        self.backend.cap_owned(pos.symbol, left)
        if left > 0:
            log(f"[{pos.symbol}] trail sold {sold} before its cancel; {left} left")
            pos.shares = left
        else:
            log(f"[{pos.symbol}] trail filled before its cancel: exit booked from its fills")
        return False

    @order_work
    async def _exit(self, pos: ActivePosition, session: str, reason: str) -> None:
        if pos.broker_trail_id is not None and not await self._release_trail(pos):
            pos.pending_exit = reason
            return
        limit_price = await self._marketable_limit(pos.symbol, "SELL", session)
        if limit_price is None:
            pos.pending_exit = reason
            log(f"[{pos.symbol}] exit deferred: no price ({reason})")
            return
        result = await self.backend.fill_limit(
            pos.symbol, "SELL", pos.shares, limit_price, **order_flags(session)
        )
        filled = int(result.get("filled") or 0) if result else 0
        if filled < pos.shares:
            # Not flat: keep tracking what's left and retry the exit every tick
            # until it's gone (finalizing here would abandon the remainder).
            pos.shares -= filled
            pos.pending_exit = reason
            log(
                f"[{pos.symbol}] exit {'partial' if filled else 'unfilled'} "
                f"{filled}/{filled + pos.shares} ({reason}); {pos.shares} left, retrying next tick"
            )
            return
        exit_price = float(result.get("avgFillPrice") or limit_price)
        await self._finalize_exit(pos.symbol, pos, reason, exit_price)

    async def _finalize_exit(
        self, symbol: str, pos: ActivePosition, reason: str, exit_price: float | None = None
    ) -> None:
        if pos.broker_trail_id is not None:
            await self.backend.cancel(pos.broker_trail_id)
        how = "(fills)"
        if exit_price is None:
            # Closed by the broker trail or by hand: the closing fills' price when they are
            # there, else the last price seen, which a stop filling through it can miss by
            # dollars (12-04: UNH's trail filled at 367.34 on the opening print, 369.13 seen).
            execs = await self.backend.executions()
            exit_price = fills.exit_fill(
                execs or [], symbol, ORDER_REF, "SLD", pos.shares, pos.entry_time
            )
        if exit_price is None:
            how = "est."
            exit_price = pos.last_market_price or pos.entry_price
        pnl = (exit_price - pos.entry_price) * pos.shares
        log(f"[{symbol}] exited @ {exit_price:.2f} {how} pnl={pnl:+.2f} ({reason})")
        self.active.pop(symbol, None)
        self._start_cooldown(symbol)

    # --- startup reconciliation ---

    async def _reconcile(self) -> None:
        """Adopt existing longs in our universe so a restart doesn't double-buy, with the
        broker trail already working on each: a second one beside it could sell twice. A plain
        stop (put back by a flatten that couldn't close) is cancelled: the software stop takes over."""
        positions = await self.backend.owned_positions_answered()
        orders = (await self.backend.open_orders_answered()) if positions else []
        for symbol, item in positions.items():
            if symbol not in SYMBOLS or (item.get("position") or 0) <= 0:
                continue
            shares = int(item["position"])
            entry = float(item.get("avgCost") or item.get("marketPrice") or 0.0)
            if entry <= 0:
                continue
            mkt = float(item.get("marketPrice") or entry)
            exit_order = await self.backend.adopt_exit_order(symbol, orders)
            trail = exit_order is not None and is_trail(exit_order)
            pos = self.active[symbol] = ActivePosition(
                symbol=symbol,
                shares=shares,
                entry_price=entry,
                entry_time=now_ny(),
                last_market_price=mkt,
                high_water=max(entry, mkt),
                # A trail is only placed once the profit is locked.
                profit_locked=trail or (mkt - entry) >= PROFIT_LOCK_DOLLARS,
                broker_trail_id=exit_order.get("orderId") if exit_order else None,
            )
            log(
                f"[{symbol}] adopted {shares} @ {entry:.2f} (mkt {mkt:.2f})"
                + (f"; existing trail {pos.broker_trail_id}" if trail else "")
            )
            if exit_order is not None and not trail:
                await self._release_trail(pos)

    # --- main loop ---

    async def _cycle(self) -> None:
        session = market_session(now_ny())
        if session == "CLOSED":
            return

        # Position management runs every cycle so the trailing stop stays tight.
        await self._monitor()

        # News polling is throttled — the feed is heavier and breaks slowly.
        now = now_ny()
        if (
            self._last_news_poll
            and (now - self._last_news_poll).total_seconds() < NEWS_POLL_SECONDS
        ):
            return
        positions = await self.backend.positions_or_none()
        if positions is None:
            return  # what is held decides what may be bought: the headlines wait
        self._last_news_poll = now

        held = {s for s, p in positions.items() if (p.get("position") or 0) != 0}
        for symbol in SYMBOLS:
            try:
                score = await self._poll_symbol_news(symbol)
            except Exception as e:
                log(f"[{symbol}] news poll error: {e}")
                continue

            # Negative-news guard: strongly bearish fresh news dumps a holding now.
            if symbol in self.active and score <= NEG_EXIT_SCORE:
                log(f"[{symbol}] bearish news (score {score:+d}) -> exiting")
                await self._exit(self.active[symbol], session, "bearish news")
                continue

            if score < ENTER_SCORE or session not in ENTRY_SESSIONS:
                continue
            if symbol in self.active or symbol in held:
                continue
            if self._in_cooldown(symbol):
                log(f"[{symbol}] bullish news but in cooldown; skip")
                continue
            await self._enter(symbol, session, score)

    async def restore_stops(self, held: dict[str, float]) -> dict[str, str | None]:
        """A flatten that couldn't close: the process is exiting, so the software stop / trail
        goes with it. Each long still held gets a broker stop at the level the software was
        holding (the trail's floor once $3 is locked, else -3%), or keeps the broker trail."""
        out: dict[str, str | None] = {}
        for symbol, shares in held.items():
            pos = self.active.get(symbol)
            if pos is None or shares <= 0:
                out[symbol] = None
                continue
            level = pos.floor if pos.profit_locked else pos.entry_price * (1 - STOP_LOSS_PCT)
            out[symbol] = await self.backend.protect(symbol, int(shares), round(level, 2), "SELL")
        return out

    async def flatten_owned(self) -> None:
        """Close only the positions this algo holds (run_algo's flatten signal)."""
        session = market_session(now_ny())
        for pos in list(self.active.values()):
            await self._exit(pos, session, "flatten")

    async def run(self) -> None:
        await self._reconcile()
        await self._baseline_seen()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | symbols={','.join(SYMBOLS)} "
            f"notional=${TARGET_NOTIONAL:.0f} enter@score>={ENTER_SCORE} "
            f"stop={STOP_LOSS_PCT * 100:.1f}% lock=${PROFIT_LOCK_DOLLARS:.0f} trail={TRAIL_PCT:.1f}%"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    run_algo(NewsSentimentAlgo(), log)


if __name__ == "__main__":
    main()
