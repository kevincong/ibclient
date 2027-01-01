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

NEWS_RULE picks the rule: this one (``trail``), ``quick`` (QuickNewsAlgo, the script's default) or ``drift``
(DriftNewsAlgo, what paper runs: buy after results or guidance the market likes, hold three days).

Run (backend must be up):
    python backend/algo/news_sentiment_algo.py
"""

import asyncio
import json
import math
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

from utils import (
    BACKEND_URL,
    BackendClient,
    algo_ref,
    clock,
    close_shifted,
    fills,
    is_trail,
    make_logger,
    now_ny,
    order_flags,
    order_work,
    run_algo,
    run_logger,
)
from utils import session as market_session
from utils.news_words import (
    ALIASES,
    company_name,
    has_word,
    jaccard,
    names_company,
    quick_score,
    score_sentiment,
    word_set,
)

# NEWS_RULE: "quick" (default, QuickNewsAlgo), "drift" (DriftNewsAlgo, pinned in the paper run_env) or "trail"
# (the base class).
RULE = os.environ.get("NEWS_RULE", "quick").strip().lower() or "quick"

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

# Relevance: IB files peer and market stories under a symbol ("HPE Stock Rises 9.2%" under MSFT). With
# REQUIRE_NAME a headline counts only if it names the company (utils/news_words.ALIASES, whole word, any case).
REQUIRE_NAME = False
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

# The quick rule (research R125): what it changes. Size, entry and exit scores and the cooldown stay.
QUICK_DELAY_MINUTES = 15  # bought this long after the headline's stamp
QUICK_TOO_OLD_MINUTES = (
    20  # first seen later than this after the stamp: not bought (a failed read, a slow round)
)
QUICK_LAST_ENTRY = time(15, 30)  # no purchase from here, and
QUICK_EXIT = time(15, 55)  # out from here (both move with an early close)
QUICK_DEDUPE = 0.6
# The backend's models (app/services/company/news_analysis_service.py). NEWS_FINBERT: FinBERT's score of every fresh headline
# goes to the log. NEWS_REQUIRE_FINBERT (quick rule): a headline the word list calls bullish is bought only if FinBERT
# agrees; bearish news stays the word list's. NEWS_SECOND_LOOK (with the latter): one FinBERT doubts is put to Claude
# when its purchase falls due (paper accounts only, the backend's rule).
FINBERT = os.environ.get("NEWS_FINBERT", "0") == "1"
REQUIRE_FINBERT = os.environ.get("NEWS_REQUIRE_FINBERT", "0") == "1"
FINBERT_MIN = float(os.environ.get("NEWS_FINBERT_MIN", "0.5"))  # P(positive) - P(negative)
SECOND_LOOK = os.environ.get("NEWS_SECOND_LOOK", "0") == "1"
# what Claude is told the purchase is for
HOLDING = "sells it at 15:55 the same day"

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
    lock_dollars = PROFIT_LOCK_DOLLARS  # the gain per share that arms the trail
    dedupe = None  # None: DEDUPE_JACCARD

    def __init__(self) -> None:
        self.stamps: dict[str, datetime | None] = {}  # the strongest fresh headline's time
        self.backend = BackendClient(log=log, owner="news_sentiment")
        self.active: dict[str, ActivePosition] = {}
        self.seen: dict[str, set[str]] = {s: set() for s in SYMBOLS}
        # (when scored, word set, bullish) per symbol, for DEDUPE_JACCARD
        self.stories: dict[str, list[tuple[datetime, frozenset[str], bool]]] = {
            s: [] for s in SYMBOLS
        }
        self._monitored = -math.inf  # clock.monotonic() of the last look at the open positions
        self.cooldown_until: dict[str, datetime] = {}
        self._last_news_poll: datetime | None = None
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- news freshness ---

    def _is_fresh(self, item: dict) -> bool:
        """Unseen-during-this-run headlines are fresh; apply a best-effort age gate."""
        dt = self._stamp_of(item)
        # Unparseable timestamp: rely on the seen-set (we only reach here for
        # a headline that appeared after startup), so treat it as fresh.
        return dt is None or (now_ny() - dt) <= timedelta(minutes=LOOKBACK_MINUTES)

    def _stamp_of(self, item: dict) -> datetime | None:
        try:
            dt = datetime.fromisoformat(item.get("time", "").split(".")[0].strip())
        except Exception:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)  # IB's headline times are UTC

    async def _baseline_seen(self) -> None:
        """Mark all currently-published headlines as seen so we only ever act on
        news that breaks while the algo is running."""
        for symbol in SYMBOLS:
            await self._monitor_if_due()
            headlines = await self.backend.news_headlines(
                symbol, total_results=HEADLINES_PER_SYMBOL
            )
            for h in headlines:
                self.seen[symbol].add(h.get("articleId", ""))
            if headlines:
                log(f"[{symbol}] baseline: {len(headlines)} existing headline(s) marked seen")

    async def _tone(self, symbol: str, headline: str) -> float | None:
        """FinBERT's score from the backend, in the log beside the word list's; None where it can't be had."""
        if not (FINBERT or REQUIRE_FINBERT):
            return None
        tones = await self.backend.news_tones([headline])
        if not tones:
            return None
        log(
            f"[{symbol}] finbert {tones[0]:+.2f} (words {score_sentiment(headline)[0]:+d}): {headline[:110]}"
        )
        return tones[0]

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
            tone = await self._tone(symbol, headline)
            if REQUIRE_NAME and not names_company(symbol, headline):
                continue
            score, report = self._score(symbol, headline)
            score = self._agreed(symbol, headline, score, tone)
            if score == 0:
                continue
            if self._is_rewrite(symbol, headline, score):
                log(f"[{symbol}] same story again, skipped: {headline[:110]}")
                continue
            log(
                f"[{symbol}] news ({'report' if report else 'general'}) "
                f"score={score:+d}: {headline[:110]}"
            )
            if abs(score) > abs(best_score):
                best_score = score
                self.stamps[symbol] = self._stamp_of(h)
        return best_score

    def _score(self, symbol: str, headline: str) -> tuple[int, bool]:
        return score_sentiment(headline)

    def _agreed(self, symbol: str, headline: str, score: int, tone: float | None) -> int:
        """The word score after the models' say; the trail rule asks them nothing."""
        return score

    def _is_rewrite(self, symbol: str, headline: str, score: int = 0) -> bool:
        """With DEDUPE_JACCARD on, whether ``headline`` retells a story scored
        for ``symbol`` in the last DEDUPE_HOURS; records it if not. A headline that scores the other
        way ("cuts" after "raises") is new news however alike the words."""
        dedupe = DEDUPE_JACCARD if self.dedupe is None else self.dedupe
        if dedupe <= 0:
            return False
        now, words = now_ny(), word_set(headline)
        recent = [
            (t, w, up)
            for t, w, up in self.stories[symbol]
            if (now - t).total_seconds() < DEDUPE_HOURS * 3600
        ]
        self.stories[symbol] = recent
        if any(up == (score > 0) and jaccard(words, w) >= dedupe for _, w, up in recent):
            return True
        recent.append((now, words, score > 0))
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
        shares = int(TARGET_NOTIONAL * await self.backend.size_today() // limit_price)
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

    async def _monitor_if_due(self) -> None:
        """Between two headline reads: a slow feed must not keep the software stops waiting."""
        if clock.monotonic() - self._monitored >= CYCLE_SECONDS:
            await self._monitor()

    async def _monitor(self) -> None:
        self._monitored = clock.monotonic()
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

            if not pos.profit_locked and price - pos.entry_price >= self.lock_dollars:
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
                profit_locked=trail or (mkt - entry) >= self.lock_dollars,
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
            await self._monitor_if_due()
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
            await self._signal(symbol, session, score)

    async def _signal(self, symbol: str, session: str, score: int) -> None:
        """A bullish headline for a symbol not held: buy now."""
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


class QuickNewsAlgo(NewsSentimentAlgo):
    """NEWS_RULE=quick: a headline that names the company is bought 15 minutes later, held with the -3% stop
    and no trail, and sold at 15:55 the same day. Regular session only."""

    lock_dollars = math.inf  # no trail
    dedupe = QUICK_DEDUPE

    def __init__(self) -> None:
        super().__init__()
        self.facts: dict[str, tuple[list[str], bool]] = {}  # symbol -> (names, is a bank)
        self.waiting: dict[str, tuple[datetime, int]] = {}  # symbol -> (buy from, score)
        self.doubted: dict[
            str, tuple[str, float]
        ] = {}  # symbol -> (headline, FinBERT's score), for Claude
        self.agreed: set[str] = set()  # symbols with a headline of this poll both call good
        self.read_at: dict[str, float | None] = {}  # the price when a doubted headline was read

    async def _facts(self, symbol: str) -> bool:
        if symbol not in self.facts:
            info = await self.backend.contract_info(symbol)
            if not info:
                return False
            kind = f"{info.get('category')} {info.get('subcategory')}".lower()
            names = [company_name(info.get("longName") or ""), *ALIASES.get(symbol, ())]
            self.facts[symbol] = ([n.lower() for n in names if n], "bank" in kind)
        return True

    async def _poll_symbol_news(self, symbol: str) -> int:
        if not await self._facts(symbol):
            return 0  # its headlines wait, unseen, until the company is known
        self.agreed.discard(symbol)
        if symbol not in self.waiting:
            self.doubted.pop(symbol, None)
        score = await super()._poll_symbol_news(symbol)
        if score <= NEG_EXIT_SCORE:
            self.waiting.pop(symbol, None)
        if symbol in self.agreed or score <= NEG_EXIT_SCORE:
            self.doubted.pop(symbol, None)  # agreed, or bad news: nothing to ask
        return score

    def _score(self, symbol: str, headline: str) -> tuple[int, bool]:
        names, bank = self.facts[symbol]
        ticker = rf"(?<![A-Za-z0-9]){re.escape(symbol)}(?![A-Za-z0-9])"  # in capitals
        if not (re.search(ticker, headline) or any(has_word(n, headline.lower()) for n in names)):
            return 0, False
        return quick_score(headline, bank)

    def _agreed(self, symbol: str, headline: str, score: int, tone: float | None) -> int:
        """A bullish score stands when FinBERT agrees, or is kept for Claude; else 0."""
        if score >= ENTER_SCORE and REQUIRE_FINBERT:
            if tone is not None and tone >= FINBERT_MIN:
                self.agreed.add(symbol)
            else:
                ask = tone is not None and SECOND_LOOK
                log(
                    f"[{symbol}] {'for Claude' if ask else 'not bought'}, FinBERT "
                    f"{'unknown' if tone is None else f'{tone:+.2f}'} < {FINBERT_MIN:g}: {headline[:110]}"
                )
                if not ask:
                    return 0
                self.doubted[symbol] = (headline, tone)
        return score

    async def _claude_buys(self, symbol: str) -> bool:
        """Claude's verdict on a doubted headline; any failure is a no."""
        headline, tone = self.doubted.pop(symbol)
        today = now_ny().date().isoformat()
        bars = await self.backend.history(symbol, "1 day", "5 D", use_rth=True) or []
        closes = [b["close"] for b in bars if str(b.get("date"))[:10] < today]
        buy, why = await self.backend.news_second_look(
            symbol=symbol,
            company=(self.facts[symbol][0] or [symbol])[0],
            headline=headline,
            tone=tone,
            holding=HOLDING,
            price=await self.backend.price(symbol),
            price_then=self.read_at.pop(symbol, None),
            prev_close=closes[-1] if closes else None,
        )
        log(f"[{symbol}] Claude: {'buy' if buy else 'skip'} - {why}")
        return buy

    def _may_buy(self, session: str) -> bool:
        return session == "RTH" and now_ny().time() < close_shifted(QUICK_LAST_ENTRY, now_ny())

    async def _signal(self, symbol: str, session: str, score: int) -> None:
        if not self._may_buy(session) or symbol in self.waiting:
            return
        stamp = self.stamps.get(symbol)
        if stamp and now_ny() - stamp > timedelta(minutes=QUICK_TOO_OLD_MINUTES):
            log(
                f"[{symbol}] bullish news from {stamp.astimezone(now_ny().tzinfo):%H:%M}: too old to buy"
            )
            self.doubted.pop(symbol, None)
            return
        if symbol in self.doubted:
            self.read_at[symbol] = await self.backend.price(symbol)
        due = (self.stamps.get(symbol) or now_ny()) + timedelta(minutes=QUICK_DELAY_MINUTES)
        self.waiting[symbol] = (due, score)
        log(
            f"[{symbol}] bullish (score {score:+d}): buying from {due.astimezone(now_ny().tzinfo):%H:%M}"
        )

    async def _cycle(self) -> None:
        await super()._cycle()
        session = market_session(now_ny())
        if session != "RTH":
            return
        if now_ny().time() >= close_shifted(QUICK_EXIT, now_ny()):
            for pos in list(self.active.values()):
                if await self.backend.market_data_live():
                    await self._exit(pos, session, "end of day")
        due = [s for s, (when, _) in self.waiting.items() if now_ny() >= when]
        if not due:
            return
        positions = await self.backend.positions_or_none()
        if positions is None:
            return  # what is held decides: the purchase waits
        for symbol in due:
            _, score = self.waiting.pop(symbol)
            held = (positions.get(symbol) or {}).get("position") or 0
            free = symbol not in self.active and not held and not self._in_cooldown(symbol)
            if not (free and self._may_buy(session)):
                self.doubted.pop(symbol, None)
                continue
            if symbol in self.doubted and not await self._claude_buys(symbol):
                continue
            await self._enter(symbol, session, score)


# The drift rule (research R135 / R137): results or guidance the market answers with a rise, held three days.
DRIFT_DELAY_MINUTES = 15  # bought this long after the news (news from before the open: after 9:30)
DRIFT_LATE_MINUTES = 5  # not bought later than this after that moment
DRIFT_NIGHT = time(20, 0)  # from here a purchase belongs to the next trading day
DRIFT_EXIT = time(15, 55)  # sold from here (moves with an early close) ...
DRIFT_HOLD_DAYS = 3  # ... on this session after the entry day
DRIFT_REACTION = 0.25  # the stock less SPY since before the news, in mean daily ranges
DRIFT_STOP_PCT = 0.10  # a GTC stop at the broker, under the entry
DRIFT_STOP_ROOM = (
    0.02  # the stop's limit this far under it: IB works no plain stop outside 9:30-16:00
)
DRIFT_MIN_PRICE = 5.0
DRIFT_MIN_DOLLARS = 20e6  # median dollar volume a day over DRIFT_DAYS
DRIFT_DAYS = 20
DRIFT_MAX_POSITIONS = 25
DRIFT_KINDS = ("earnings", "guidance")
PROTECT_SECONDS = 300  # how often the broker stops are checked
SOLD_QUIET_SECONDS = (
    60  # no stop this long after a sale: the positions list can still show the shares
)
# Stocks other algos are pinned to: never bought here (IB nets an account's shares by symbol).
EXCLUDE = {s.strip().upper() for s in os.environ.get("NEWS_EXCLUDE", "").split(",") if s.strip()}


def first_open(due: datetime) -> datetime:
    """``due``, or with the market shut then, the delay after its next opening."""
    if market_session(due) != "CLOSED":
        return due
    step = due.replace(minute=due.minute - due.minute % 5, second=0, microsecond=0)
    for _ in range(12 * 24 * 6):  # no closure is longer
        step += timedelta(minutes=5)
        if market_session(step) != "CLOSED":
            return step + timedelta(minutes=DRIFT_DELAY_MINUTES)
    return due


class DriftNewsAlgo:
    """NEWS_RULE=drift. Reads the backend's news feed, so any company whose results filing (SEC 8-K) arrives can
    be bought, and results / guidance headlines of the watched names. 15 minutes after the news, if the stock has
    risen against SPY by a quarter of its usual daily range since before it, buys about $1,000 with a stop 10%
    under, and sells at 15:55 on the third session after. Long only, in every session, overnight too. The stop is a
    GTC stop-limit, which IB works 4:00-20:00; overnight the price is watched (``BackendClient.stop_failed``)."""

    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="news_sentiment")
        self.path = os.path.join(run_logger.LOG_DIR, "news_sentiment.open.json")
        self.active: dict[str, dict] = {}  # symbol -> shares, entry, day, stop, stop_id, since
        self.done: dict[str, str] = {}  # symbol -> the day it was last decided on
        self.events: dict[str, dict] = {}  # symbol -> today's news: {at, title}
        self.facts: dict[str, list[str]] = {}
        self.cursor = 0
        self._reread = -math.inf
        self._polled = -math.inf
        self._protected = -math.inf
        self._sold_at: dict[str, float] = {}
        self.notes_path = os.path.join(run_logger.LOG_DIR, "news_sentiment.decisions.jsonl")
        self._noted: set[tuple[str, str]] = set()
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- what is held, across restarts ---

    def _save(self) -> None:
        try:
            run_logger.write_atomic(
                self.path, json.dumps({"active": self.active, "done": self.done})
            )
        except OSError as e:
            log(f"state error: {e}")

    def _load(self) -> None:
        try:
            with open(self.path) as f:
                data = json.load(f)
            self.active, self.done = dict(data["active"]), dict(data["done"])
        except OSError, ValueError, KeyError, TypeError:
            pass

    def _note(self, symbol: str, decision: str, why: str) -> None:
        """What was done about a story, once: for the dashboard's News card and the log."""
        event = self.events.get(symbol)
        if event is None or (symbol, event["at"].isoformat()) in self._noted:
            return
        news_at = event["at"].isoformat()
        self._noted.add((symbol, news_at))
        log(f"[{symbol}] results / guidance of {news_at[5:16]}: {decision}, {why}")
        row = dict(
            time=now_ny().isoformat(), symbol=symbol, news=news_at, decision=decision, why=why
        )
        try:
            with open(self.notes_path, "a") as f:
                f.write(json.dumps(row) + "\n")
        except OSError as e:
            log(f"decision not recorded: {e}")

    def _read_notes(self) -> None:
        try:
            with open(self.notes_path) as f:
                rows = [json.loads(line) for line in f if line.strip()]
            self._noted = {(r["symbol"], r["news"]) for r in rows}
        except OSError, ValueError, KeyError, TypeError:
            pass

    async def _reconcile(self) -> None:
        self._load()
        self._read_notes()
        owned = await self.backend.owned_positions_answered()
        for symbol in list(self.active):
            if symbol not in owned:
                await self._booked(symbol, "closed while stopped")
        today = now_ny().date().isoformat()
        for symbol, item in owned.items():
            shares = int(item.get("position") or 0)
            if shares <= 0:
                continue
            if symbol not in self.active:
                entry = float(item.get("avgCost") or item.get("marketPrice") or 0)
                if entry <= 0:
                    continue
                self.active[symbol] = dict(
                    entry=entry,
                    day=today,
                    stop=round(entry * (1 - DRIFT_STOP_PCT), 2),
                    stop_id=None,
                    since=now_ny().isoformat(),
                )
                log(
                    f"[{symbol}] adopted {shares} @ {entry:.2f}: held {DRIFT_HOLD_DAYS} sessions from today"
                )
            self.active[symbol]["shares"] = shares
        await self._protect(force=True)
        self._save()

    async def _protect(self, force: bool = False) -> None:
        """Every holding has one GTC stop at the broker for its shares."""
        if not force and clock.monotonic() - self._protected < PROTECT_SECONDS:
            return
        self._protected = clock.monotonic()
        orders = await self.backend.open_orders()
        if orders is None:
            return
        for symbol, pos in self.active.items():
            if clock.monotonic() - self._sold_at.get(symbol, -math.inf) < SOLD_QUIET_SECONDS:
                self._protected = -math.inf  # looked at again until the sale shows
                continue
            if any(
                o.get("symbol") == symbol
                and o.get("orderRef") == ORDER_REF
                and str(o.get("action", "")).upper() == "SELL"
                and str(o.get("orderType", "")).upper() == "LMT"
                for o in orders
            ):
                continue  # a sale is resting (outside 9:30-16:00): a stop beside it could sell twice
            kept = await self.backend.adopt_exit_order(symbol, orders)
            if kept is not None:
                pos["stop_id"] = kept.get("orderId")
            if await self._cover(symbol, pos["shares"], pos["stop"]) is None:
                log(f"[{symbol}] stop error: nothing covers {pos['shares']} shares")

    async def _cover(self, symbol: str, shares: int, stop: float) -> str | None:
        return await self.backend.protect(
            symbol,
            shares,
            stop,
            "SELL",
            tif="GTC",
            limit_price=round(stop * (1 - DRIFT_STOP_ROOM), 2),
            outside_rth=True,
        )

    # --- the news ---

    async def _read_feed(self) -> None:
        """New results and guidance. All of the feed is read, so filings of companies nobody watches count too."""
        if (
            clock.monotonic() - self._reread >= 600
        ):  # from the start now and then: a restarted backend
            self.cursor, self._reread = 0, clock.monotonic()
        await self.backend.news_feed(
            since=10**12, symbols=SYMBOLS, limit=1
        )  # keeps their headlines coming
        data = await self.backend.news_feed(since=self.cursor, limit=5000)
        if data is None:
            return
        self.cursor = data.get("seq", self.cursor)
        for item in data.get("items", []):
            symbol = item.get("symbol", "")
            if item.get("kind") not in DRIFT_KINDS or item.get("same_as") or symbol in EXCLUDE:
                continue
            if not item.get("source", "").startswith("SEC") and not await self._names(
                symbol, item["title"]
            ):
                continue
            at = datetime.fromisoformat(item["time"])
            known = self.events.get(symbol)
            if known is None or at.date() > known["at"].date():  # the first of a day is the news
                self.events[symbol] = {"at": at, "title": item["title"]}

    async def _names(self, symbol: str, headline: str) -> bool:
        if symbol not in self.facts:
            info = await self.backend.contract_info(symbol)
            if not info:
                return False
            names = [company_name(info.get("longName") or ""), *ALIASES.get(symbol, ())]
            self.facts[symbol] = [n.lower() for n in names if n]
        ticker = rf"(?<![A-Za-z0-9]){re.escape(symbol)}(?![A-Za-z0-9])"
        return bool(re.search(ticker, headline)) or any(
            has_word(n, headline.lower()) for n in self.facts[symbol]
        )

    # --- entries ---

    async def _daily(self, symbol: str) -> list[dict] | None:
        """The finished daily bars, oldest first; None when they can't be read or are too few."""
        today = now_ny().date().isoformat()
        bars = await self.backend.history(symbol, "1 day", "2 M", use_rth=True) or []
        done = [b for b in bars if str(b.get("date"))[:10] < today]
        return done if len(done) >= DRIFT_DAYS else None

    async def _before(self, symbol: str, at: datetime, prior: dict) -> float | None:
        """The last price before ``at``: the previous close for news since then, else today's last minute before."""
        if at < now_ny().replace(hour=9, minute=31, second=0, microsecond=0):
            return float(prior["close"])
        bars = await self.backend.history(symbol, "1 min", "1 D", use_rth=False) or []
        closes = [
            b["close"]
            for b in bars
            if datetime.fromisoformat(str(b["date"])) + timedelta(minutes=1) <= at
        ]
        return float(closes[-1]) if closes else None

    async def _consider(self, symbol: str, event: dict) -> None:
        now = now_ny()
        at = event["at"]
        today = now.date().isoformat()
        due = first_open(at + timedelta(minutes=DRIFT_DELAY_MINUTES))
        if now < due:
            return
        if self.done.get(symbol) == today or symbol in self.active:
            return
        late = now > due + timedelta(minutes=DRIFT_LATE_MINUTES)
        if late:
            self._note(symbol, "missed", f"seen after {due:%H:%M} + {DRIFT_LATE_MINUTES} min")
            self.events.pop(symbol, None)
            return
        bars = await self._daily(symbol)
        spy = await self._daily("SPY")
        if bars is None or spy is None:
            return  # unreadable or too new: asked again until it is too late
        prior = bars[-1]
        closed = datetime.fromisoformat(str(prior["date"])[:10]).replace(tzinfo=now.tzinfo)
        closed = datetime.combine(
            closed.date(), close_shifted(time(16, 0), closed), tzinfo=now.tzinfo
        )
        if at <= closed:
            self._note(symbol, "old", "the market has had a session with it")
            self.events.pop(symbol, None)  # old news: the market has had a session with it
            return
        last = bars[-DRIFT_DAYS:]
        price_then = float(prior["close"])
        dollars = sorted(b["close"] * b["volume"] for b in last)[DRIFT_DAYS // 2]
        if price_then < DRIFT_MIN_PRICE or dollars < DRIFT_MIN_DOLLARS:
            self._decided(symbol, today, f"not liquid enough (${dollars / 1e6:.0f}M a day)")
            return
        if not await self.backend.market_data_live():
            return
        ref, ref_spy = await self._before(symbol, at, prior), await self._before("SPY", at, spy[-1])
        price, price_spy = await self.backend.price(symbol), await self.backend.price("SPY")
        if not (ref and ref_spy and price and price_spy):
            return
        usual = sum((b["high"] - b["low"]) / b["close"] for b in last) / DRIFT_DAYS
        reaction = (price / ref - 1) - (price_spy / ref_spy - 1)
        if reaction < DRIFT_REACTION * usual:
            self._decided(
                symbol,
                today,
                f"reaction {reaction * 100:+.1f}% under {DRIFT_REACTION * usual * 100:.1f}%",
            )
            return
        await self._enter(symbol, today, reaction, event["title"])

    def _decided(self, symbol: str, day: str, why: str) -> None:
        self.done[symbol] = day
        self._save()
        self._note(symbol, "skipped", why)

    @order_work
    async def _enter(self, symbol: str, day: str, reaction: float, title: str) -> None:
        positions = await self.backend.positions_or_none()
        if positions is None:
            return
        if (positions.get(symbol) or {}).get("position"):
            self._decided(symbol, day, "already held in the account")
            return
        if len(self.active) >= DRIFT_MAX_POSITIONS:
            self._decided(symbol, day, f"{DRIFT_MAX_POSITIONS} positions held")
            return
        quote = await self.backend.quote(symbol)
        spread = quote.get("spread_pct") if quote else None
        ask = quote.get("ask") if quote else None
        if not ask or spread is None or spread > MAX_SPREAD_PCT:
            return  # asked again while there is time
        limit = round(ask * (1 + QUOTE_BUFFER_PCT), 2)
        shares = int(TARGET_NOTIONAL * await self.backend.size_today() // limit)
        if shares < 1:
            self._decided(symbol, day, "a share costs more than the trade's size")
            return
        stop = round(limit * (1 - DRIFT_STOP_PCT), 2)
        log(
            f"[{symbol}] NEWS BUY {shares} @ {limit:.2f} (reaction {reaction * 100:+.1f}%): {title[:100]}"
        )
        since = now_ny()
        self.done[symbol] = day  # before the order: a lost answer must not buy twice
        self._save()
        result = await self.backend.fill_limit(
            symbol, "BUY", shares, limit, **order_flags(market_session(now_ny()))
        )
        filled = int((result or {}).get("filled") or 0)
        if filled <= 0:
            self._note(symbol, "unfilled", f"{shares} @ {limit:.2f} did not fill")
            return
        entry = float(result.get("avgFillPrice") or limit)
        self.active[symbol] = dict(
            shares=filled,
            entry=entry,
            day=(since.date() + timedelta(days=since.time() >= DRIFT_NIGHT)).isoformat(),
            stop=stop,
            stop_id=None,
            since=since.isoformat(),
        )
        self._save()
        self._note(
            symbol, "bought", f"{filled} @ {entry:.2f}, rose {reaction * 100:+.1f}% against SPY"
        )
        if await self._cover(symbol, filled, stop) is None:
            log(f"[{symbol}] stop error: nothing covers {filled} shares")
        self._protected = -math.inf  # the next look keeps the stop's id
        log(
            f"[{symbol}] filled {filled} @ {entry:.2f} | stop {stop:.2f}, held {DRIFT_HOLD_DAYS} sessions"
        )

    # --- exits ---

    async def _booked(self, symbol: str, reason: str) -> None:
        pos = self.active.pop(symbol)
        self._sold_at.pop(symbol, None)
        self._save()
        await self._drop_stops(symbol)
        since = datetime.fromisoformat(pos["since"])
        price = fills.exit_fill(
            await self.backend.executions() or [], symbol, ORDER_REF, "SLD", pos["shares"], since
        )
        if price is None:  # fills of an earlier day aren't there to read
            log(f"[{symbol}] exited, price unknown ({reason})")
            return
        log(
            f"[{symbol}] exited @ {price:.2f} (fills) pnl={(price - pos['entry']) * pos['shares']:+.2f} ({reason})"
        )

    @order_work
    async def _sell(self, symbol: str, reason: str) -> None:
        pos = self.active[symbol]
        if await self.backend.exited(symbol, pos["shares"], pos.get("stop_id")):
            await self._booked(symbol, "stop")
            return
        if await self.backend.close_symbol(symbol, pos["shares"]):
            self._sold_at[symbol] = clock.monotonic()
        else:
            log(f"[{symbol}] close {self.backend.close_outcome(symbol)} ({reason})")
        self._protected = -math.inf  # still held on the next look: its stop goes back

    async def _drop_stops(self, symbol: str) -> None:
        """A closed position leaves no stop of ours behind (closed by hand, a GTC stop outlives it)."""
        for order in await self.backend.open_orders() or []:
            if (
                order.get("symbol") == symbol
                and order.get("orderRef") == ORDER_REF
                and str(order.get("action", "")).upper() == "SELL"
                and str(order.get("orderType", "")).upper() in ("STP", "STP LMT")
            ):
                log(f"[{symbol}] cancelling the stop left behind ({order.get('orderId')})")
                await self.backend.cancel(order.get("orderId"))

    async def _sessions_after(self, day: str) -> int | None:
        """Sessions since ``day``, today included."""
        spy = await self._daily("SPY")
        if spy is None:
            return None
        return (
            1 + sum(1 for b in spy if str(b["date"])[:10] > day)
            if day < now_ny().date().isoformat()
            else 0
        )

    async def _monitor(self) -> None:
        if not self.active:
            return
        owned = await self.backend.owned_positions()
        if owned is None:
            return
        for symbol in list(self.active):
            item = owned.get(symbol)
            if not item or not item.get("position"):
                await self._booked(symbol, "closed")
        if not self.active or not await self.backend.market_data_live():
            return
        exit_time = now_ny().time() >= close_shifted(DRIFT_EXIT, now_ny())
        for symbol, pos in list(self.active.items()):
            pos["shares"] = int(owned[symbol]["position"])
            price = float(owned[symbol].get("marketPrice") or 0)
            held = await self._sessions_after(pos["day"])
            if held is not None and (
                held > DRIFT_HOLD_DAYS or (held == DRIFT_HOLD_DAYS and exit_time)
            ):
                await self._sell(symbol, f"{DRIFT_HOLD_DAYS} sessions held")
            elif price and await self.backend.stop_failed(symbol, 1, pos["stop"], price):
                await self._sell(symbol, "stop did not fire")
        await self._protect()

    # --- the loop ---

    async def _cycle(self) -> None:
        if market_session(now_ny()) == "CLOSED":
            return
        await self._monitor()
        if clock.monotonic() - self._polled < NEWS_POLL_SECONDS:
            return
        self._polled = clock.monotonic()
        await self._read_feed()
        for symbol, event in list(self.events.items()):
            try:
                await self._consider(symbol, event)
            except Exception as e:
                log(f"[{symbol}] entry error: {e}")

    async def restore_stops(self, held: dict[str, float]) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for symbol, shares in held.items():
            pos = self.active.get(symbol)
            out[symbol] = (
                await self._cover(symbol, int(shares), pos["stop"]) if pos and shares > 0 else None
            )
        return out

    async def flatten_owned(self) -> None:
        for symbol in list(self.active):
            await self._sell(symbol, "flatten")

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | rule=drift, any company's results filing, headlines of "
            f"{len(SYMBOLS)} names, notional=${TARGET_NOTIONAL:.0f} stop={DRIFT_STOP_PCT * 100:.0f}% "
            f"hold={DRIFT_HOLD_DAYS} sessions, holding {len(self.active)}"
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def make_algo() -> NewsSentimentAlgo | DriftNewsAlgo:
    """The rule that runs (NEWS_RULE); the backtester asks here too."""
    if RULE == "drift":
        return DriftNewsAlgo()
    return QuickNewsAlgo() if RULE == "quick" else NewsSentimentAlgo()


def main() -> None:
    run_algo(make_algo(), log)


if __name__ == "__main__":
    main()
