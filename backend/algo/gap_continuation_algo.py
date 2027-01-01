"""Gap continuation algo ("gap and go").

Once a day, half an hour after the open, rank the active names by the size of
their overnight gap (today's open vs yesterday's close) and sell the biggest
gap-downs short. Hold to the close. (``GAP_LONGS=1`` also buys the gap-ups, as it
did until 2026-12: the big ones fell too, see "Longs" below.)

Why: a large gap on an active stock is news being priced, and the pricing
rarely finishes at the open (the intraday-momentum evidence of Gao/Han/Li/Zhou
and the "stocks in play" work of Zarattini/Barbon/Aziz). On this repo's bars
the overnight gap was the strongest of ~30 intraday signals tested: it
predicted the 10:00-to-close move both across stocks and by sign, while the
first minutes after the open predicted nothing.

Rules:
  * Universe: the TOP_TRADE_RATE scanner names at decision time (or
    ``GAP_SYMBOLS``), price >= MIN_PRICE. With ``GAP_UNIVERSE_SCANS`` (e.g.
    ``HIGH_OPEN_GAP,LOW_OPEN_GAP``, off by default) it is instead the top
    ``GAP_UNIVERSE_TOP`` of each IB scan, market-wide and filtered like the
    Scan Recorder (price > $5, average volume > 1M, market cap > $1B), so a
    backtest on the recordings sees the same lists. The algo's own daily-bar
    gap still ranks and gates them.
  * Signal: |gap| >= MIN_GAP_PCT; the TOP_N largest are entered at
    DECISION_TIME with a marketable limit, one attempt each. Skipped names
    (spread too wide, no fill) are replaced by the next in the ranking. One
    entry pass a day: it is saved in ``logs/gap_continuation.day.json``
    (``utils.day_state``), so a restart in the window doesn't run a second one;
    without that file, a fill of the algo's own since DECISION_TIME today
    stands in.
  * Size: a fixed notional per position. The edge is a fraction of a percent
    per trade, so commissions have to stay small against the position: at
    IBKR's $1 minimum per order, $1,500 costs 0.13% a round trip.
  * Longs: off (``GAP_LONGS``). On 1,218 days (2022-02..2026-12, the 5 largest gaps among
    stocks trading $20M a day, real 1-minute bars, 0.2% of costs a round trip) buying the
    gap-ups and shorting the gap-downs lost about $4.60 a trade; shorting only the 5 largest
    gap-downs with the wider stop came out even, and was better in every year.
  * Stop: a broker stop STOP_ATR_MULT daily ATRs from entry. It is a disaster
    stop, not a trade-management tool: tighter stops lost money in testing,
    because a gap name's noise is wide and the edge is in holding to the close.
  * Exit: flatten 5 minutes before the (real) close. Nothing is held overnight.
    By default (``GAP_EXIT_MOC=0`` turns it off) each position instead gets a market-on-close order at MOC_AT (15:45, close-shifted) in its stop's
    OCA group, so it exits in the closing auction without paying the spread;
    a position whose MOC wasn't accepted still closes at FLATTEN_AT.
  * After the close: any position still held (a failed 15:55 close, one the
    auction left) has its close resent every cycle until a positions read shows
    it flat, overnight included; booked only then.

This process does NOT open its own IBKR connection. It drives the always-running
FastAPI backend (which holds the single IB session) over HTTP.

Run (backend must be up):
    python backend/algo/gap_continuation_algo.py
"""

import asyncio
import itertools
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time

from utils import (
    BACKEND_URL,
    DEAD_ORDER_STATES,
    BackendClient,
    algo_ref,
    breakeven_stop,
    close_shifted,
    commission,
    fills,
    half_spread,
    is_rth,
    make_logger,
    now_ny,
    order_work,
    run_algo,
    session,
)
from utils.client import ORDER_DONE_STATES
from utils.day_state import DayState

ORDER_REF = algo_ref("gap_continuation")  # BackendClient(owner="gap_continuation") tags our orders

# Fixed universe instead of the scanner (comma-separated), e.g. for testing.
SYMBOLS = [s.strip().upper() for s in os.environ.get("GAP_SYMBOLS", "").split(",") if s.strip()]
# Never traded (comma-separated): names other algos trade in the same account,
# where IB would net the two positions.
EXCLUDE = {s.strip().upper() for s in os.environ.get("GAP_EXCLUDE", "").split(",") if s.strip()}
# No leveraged or inverse products (default on since R63 G1, 2026-12-15; GAP_SKIP_LEVERAGED=0 = off): an ETF / ETN
# whose IB long name reads like one (`is_leveraged`). They gap with their index, so they doubled up the basket's
# market bet. A name IB doesn't describe is kept, as in the test.
SKIP_LEVERAGED = os.environ.get("GAP_SKIP_LEVERAGED", "1") != "0"
SCAN_LIMIT = 50  # scanner names considered when no fixed universe is set
# Universe from IB scans instead (comma-separated scan codes; off when empty).
UNIVERSE_SCANS: str | list[str] = os.environ.get("GAP_UNIVERSE_SCANS", "")
UNIVERSE_TOP = int(os.environ.get("GAP_UNIVERSE_TOP", "20"))  # names taken from each scan
UNIVERSE_PARAMS = {  # the Scan Recorder's filters for its gap jobs (scans.CORE)
    "price_above": "5",
    "avg_volume_above": "1000000",
    "market_cap_above_m": "1000",
}

# Cadence
CYCLE_SECONDS = 15

# Session times (US Eastern)
RTH_CLOSE = time(16, 0)
DECISION_TIME = time(10, 0)  # the open's noise is over; the gap's drift is not
ENTRY_END = time(10, 30)  # started later than this: no trades today
FLATTEN_AT = time(15, 55)
# Exit in the closing auction (default on since 2026-12-12; GAP_EXIT_MOC=0 = the 15:55 close): an MOC at
# MOC_AT, before the exchanges' cutoffs (NYSE 15:50, Nasdaq 15:55), joining the stop's OCA group.
EXIT_MOC = os.environ.get("GAP_EXIT_MOC", "1") != "0"
MOC_OCA_TYPE = 3  # the stop + MOC group: IB takes an MOC only without block (12-14)
MOC_AT = time(15, 45)
MOC_SETTLE = 120  # seconds after the close before a position the MOC left is closed by hand

# Signal
MIN_GAP_PCT = 0.01  # |open / previous close - 1| must be at least this
MAX_GAP_PCT = 0.5  # beyond this it is a split, a symbol change or bad data
MIN_PRICE = 5.0
TOP_N = int(os.environ.get("GAP_TOP_N", "5"))  # positions opened per day
MAX_ATTEMPTS = 2 * TOP_N  # ranked candidates tried before giving up
ALLOW_LONG = os.environ.get("GAP_LONGS", "0") == "1"  # gap-ups are bought (off: they lost)
ALLOW_SHORT = os.environ.get("GAP_SHORTS", "1") != "0"  # gap-downs are shorted
# Research switch (tested, off by default): skip a gap-down short whose symbol is under SEC
# Rule 201 (or whose state is unknown) and try the next candidate. Most big gap-downs trigger
# the restriction at the open, and IB then works the short above the bid. That entry costs more,
# but on paper 2026-12-14..23 the 7 restricted shorts made money and the other 9 lost it.
SKIP_SSR_SHORTS = os.environ.get("GAP_SKIP_SSR_SHORTS", "0") == "1"

# Sizing / risk
NOTIONAL = float(os.environ.get("GAP_NOTIONAL", "1500"))  # $ per position
STOP_ATR_MULT = float(os.environ.get("GAP_STOP_ATR", "3"))  # disaster stop: daily ATRs from entry
# Research options (off by default; the 2026-11-25 pre-registered gap test, variants BE and BK):
# BE: once a position is GAP_BE_ATR daily ATRs in profit, IB moves its stop to break-even after
# all costs (an IB adjustable stop, so it works while the algo is down; the half-spread is the
# entry's: IB can't read a quote at the trigger). No trail.
BE_ATR = float(os.environ.get("GAP_BE_ATR", "0"))
# BK: the basket's open P&L net of all costs (both commissions and the exit's half-spread,
# marked at the mid) arms once it reaches GAP_BASKET_ARM x the basket's summed stop risk; then
# every position closes when it falls to (1 - GAP_BASKET_GIVEBACK) of its peak.
BASKET_GIVEBACK = float(os.environ.get("GAP_BASKET_GIVEBACK", "0"))
BASKET_ARM = float(os.environ.get("GAP_BASKET_ARM", "0.5"))
ATR_DAYS = 14
MIN_ATR_DAYS = 3  # fewer prior daily bars than this: no stop width, no trade
DAILY_BARS = "30 D"

# Execution
QUOTE_BUFFER_PCT = 0.001  # cross the touch by 0.1% (marketable limit)
MAX_SPREAD_PCT = 0.003  # skip entries when spread/mid > 0.3%

ENTRY_SETTLE_SECONDS = 15  # grace before treating a fresh fill as "gone"

log = make_logger("gap_continuation")


@dataclass
class GapCandidate:
    symbol: str
    gap: float  # today's open / previous close - 1
    atr: float  # average daily true range, $ (prior sessions)

    @property
    def side(self) -> int:
        return 1 if self.gap > 0 else -1


@dataclass
class ActivePosition:
    symbol: str
    side: int  # +1 long, -1 short
    shares: int
    entry_price: float
    stop_price: float
    entry_time: datetime
    last_market_price: float = 0.0
    stop_id: int | None = None
    oca_group: str | None = None  # the stop's OCA group as TWS named it (GAP_EXIT_MOC)
    moc_id: int | None = None  # the accepted market-on-close order
    close_id: int | None = None  # the last after-hours close sent
    closed: int = 0  # shares its earlier after-hours closes already closed

    @property
    def held(self) -> int:
        """What is left to close. ``shares`` stays the entry's: the exit is booked over all of it."""
        return self.shares - self.closed

    @property
    def risk(self) -> float:
        """$ lost if the disaster stop fills at its level."""
        return abs(self.entry_price - self.stop_price) * self.shares


def net_open_pnl(pos: ActivePosition, quote: dict) -> float | None:
    """``pos``'s open P&L at the mid, net of both commissions and the exit's half-spread
    (the BK basket's mark); None without a two-sided quote."""
    bid, ask = quote.get("bid"), quote.get("ask")
    if not bid or not ask or ask < bid:
        return None
    mid = (bid + ask) / 2
    gross = pos.side * (mid - pos.entry_price) * pos.shares
    fees = commission(pos.shares, pos.entry_price) + commission(pos.shares, mid)
    return gross - fees - half_spread(quote) * pos.shares


# The pre-registered classifier (2026-11-25), on IB's ContractDetails long name.
LEVERAGED_NAME = re.compile(r"(\d(\.\d+)?X\b|ULTRA|INVERSE|SHORT|\bBEAR\b|\bBULL\b|\bBE\b|\bBL\d)")


def is_leveraged(info: dict | None) -> bool:
    """A leveraged or inverse product: an ETF / ETN whose long name matches ``LEVERAGED_NAME``
    (e.g. 'PROSHARES ULTRAPRO QQQ', 'GRANITESH 2X LNG NVDA ETF', 'DIREX DAI SEMI BE 3X ETF')."""
    if not info or info.get("stockType") not in ("ETF", "ETN"):
        return False
    return bool(LEVERAGED_NAME.search((info.get("longName") or "").upper()))


def scan_codes(value: str | list[str]) -> list[str]:
    """``UNIVERSE_SCANS`` as a list: a backtest ``--set`` gives the comma
    string (``HIGH_OPEN_GAP,LOW_OPEN_GAP``), not a list."""
    items = value.split(",") if isinstance(value, str) else value
    return [s.strip() for s in items if s.strip()]


def gap_and_atr(daily: list[dict], today: str) -> tuple[float, float] | None:
    """(gap, ATR) from daily bars whose last bar is today's (partial) session.

    ``today`` is YYYYMMDD. None when today's bar or enough history is missing.
    """
    bars = [b for b in daily if b.get("close") and b.get("open")]
    if len(bars) < MIN_ATR_DAYS + 1:
        return None
    if str(bars[-1].get("date", "")).replace("-", "")[:8] != today:
        return None  # no bar for today yet (halted, or data behind)
    prior = bars[:-1][-(ATR_DAYS + 1) :]
    ranges = []
    for prev, bar in itertools.pairwise(prior):
        ranges.append(
            max(
                bar["high"] - bar["low"],
                abs(bar["high"] - prev["close"]),
                abs(bar["low"] - prev["close"]),
            )
        )
    if not ranges:
        ranges = [prior[-1]["high"] - prior[-1]["low"]]
    atr = sum(ranges) / len(ranges)
    prev_close = prior[-1]["close"]
    if atr <= 0 or prev_close <= 0:
        return None
    return bars[-1]["open"] / prev_close - 1, atr


class GapContinuationAlgo:
    def __init__(self) -> None:
        self.backend = BackendClient(log=log, owner="gap_continuation")
        self.active: dict[str, ActivePosition] = {}
        self.entered_today = False  # the day's one entry pass has run (saved in day_state)
        self.day_state = DayState("gap_continuation")
        self.daily_pnl: float = 0.0
        self.basket_peak: float | None = None  # BK: the armed basket's best net P&L
        self.basket_exit = False  # BK: the give-back fired; close what is left
        self._day: date | None = None
        self._running = False

    async def close(self) -> None:
        await self.backend.aclose()

    # --- gating ---

    def _entry_window(self) -> bool:
        return DECISION_TIME <= now_ny().time() < ENTRY_END

    def _time_for_moc(self) -> bool:
        now = now_ny()
        return EXIT_MOC and close_shifted(MOC_AT, now) <= now.time() < close_shifted(
            FLATTEN_AT, now
        )

    def _seconds_after_close(self) -> float | None:
        """Seconds since today's (real) close, None before it."""
        now = now_ny()
        close = datetime.combine(now.date(), close_shifted(RTH_CLOSE, now), now.tzinfo)
        return (now - close).total_seconds() if now >= close else None

    def _time_to_flatten(self) -> bool:
        # Anchored to today's real close: 12:55 on a 13:00 early-close day.
        now = now_ny()
        return close_shifted(FLATTEN_AT, now) <= now.time() < close_shifted(RTH_CLOSE, now)

    def _reset_day_if_needed(self) -> None:
        today = now_ny().date()
        if self._day != today:
            self._day = today
            self.entered_today = bool(self.day_state.load(today).get("entered"))
            self.daily_pnl = 0.0
            self.basket_peak, self.basket_exit = None, False
            log("new session: entry pass / daily P&L reset")
            if self.entered_today:
                log("today's entry pass already ran (saved): no second one")

    def _mark_entered(self) -> None:
        """The day's one entry pass has run, saved so a restart doesn't run another."""
        self.entered_today = True
        if self._day is not None and not self.day_state.save(self._day, entered=True):
            log(f"could not save today's entry pass to {self.day_state.path}")

    # --- signal ---

    async def _universe(self) -> list[str]:
        if UNIVERSE_SCANS:
            return await self._scan_universe()
        if SYMBOLS:
            return SYMBOLS
        data = await self.backend.get("/watchlist/top-trade-rate", params={"limit": SCAN_LIMIT})
        if not data or not data.get("success"):
            return []
        return list(dict.fromkeys(data["data"].get("symbols", [])))

    async def _scan_universe(self) -> list[str]:
        """The top names of every scan in ``UNIVERSE_SCANS``, in scan order.
        Empty if any scan failed (or, in a backtest, wasn't recorded): a list
        missing one side isn't the universe the test is about."""
        params = {**UNIVERSE_PARAMS, "limit": UNIVERSE_TOP}
        out: dict[str, None] = {}
        for code in scan_codes(UNIVERSE_SCANS):
            data = await self.backend.get(f"/watchlist/scan/{code}", params=params)
            if not data or not data.get("success"):
                return []
            symbols = data["data"].get("symbols") or []
            out.update(dict.fromkeys(s.upper() for s in symbols[:UNIVERSE_TOP]))
        return list(out)

    async def _candidates(self) -> list[GapCandidate]:
        """Today's gappers, largest |gap| first."""
        today = now_ny().strftime("%Y%m%d")
        out = []
        for symbol in await self._universe():
            if symbol in EXCLUDE:
                continue
            if SKIP_LEVERAGED and is_leveraged(await self.backend.contract_info(symbol)):
                log(f"[{symbol}] skipped: leveraged / inverse product")
                continue
            daily = await self.backend.history(symbol, "1 day", DAILY_BARS, use_rth=True)
            read = gap_and_atr(daily, today)
            if read is None:
                continue
            gap, atr = read
            if not MIN_GAP_PCT <= abs(gap) <= MAX_GAP_PCT:
                continue
            if not (ALLOW_LONG if gap > 0 else ALLOW_SHORT):
                continue
            out.append(GapCandidate(symbol, gap, atr))
        out.sort(key=lambda c: -abs(c.gap))
        return out

    # --- entries ---

    async def _enter_gappers(self, held: set[str]) -> None:
        """The day's one entry pass."""
        if not await self.backend.market_data_live():
            return  # delayed/frozen prices: wait (the window is 30 minutes)
        candidates = await self._candidates()
        if not candidates and not await self._universe():
            return  # scanner unreachable: try again next cycle
        self._mark_entered()
        log(
            f"{len(candidates)} gapper(s) >= {MIN_GAP_PCT * 100:.1f}%: "
            + ", ".join(f"{c.symbol} {c.gap * 100:+.1f}%" for c in candidates[:MAX_ATTEMPTS])
        )
        opened = 0
        for cand in candidates[:MAX_ATTEMPTS]:
            if opened >= TOP_N:
                break
            if cand.symbol in self.active or cand.symbol in held:
                continue  # never stack on a position someone else holds
            try:
                if await self._open_position(cand):
                    opened += 1
            except Exception as e:
                log(f"[{cand.symbol}] entry error: {e}")

    @order_work
    async def _open_position(self, cand: GapCandidate) -> bool:
        symbol, side = cand.symbol, cand.side
        if SKIP_SSR_SHORTS and side < 0:
            restricted = await self.backend.ssr(symbol)
            if restricted is not False:
                state = "restricted" if restricted else "unknown"
                log(f"[{symbol}] short skipped: Rule 201 {state}")
                return False
        quote = await self.backend.quote(symbol)
        bid = quote.get("bid") if quote else None
        ask = quote.get("ask") if quote else None
        if not bid or not ask:
            log(f"[{symbol}] entry skipped: no live bid/ask")
            return False
        spread = quote.get("spread_pct")
        if spread is not None and spread > MAX_SPREAD_PCT:
            log(
                f"[{symbol}] entry skipped: spread {spread * 100:.2f}% > {MAX_SPREAD_PCT * 100:.2f}%"
            )
            return False
        if ask < MIN_PRICE:
            log(f"[{symbol}] entry skipped: price {ask:.2f} < {MIN_PRICE:.2f}")
            return False

        touch = ask if side > 0 else bid
        limit_price = round(touch * (1 + side * QUOTE_BUFFER_PCT), 2)
        shares = int(NOTIONAL * await self.backend.size_today() // limit_price)
        if shares < 1:
            return False
        stop_price = round(limit_price - side * STOP_ATR_MULT * cand.atr, 2)
        if stop_price <= 0:
            return False

        action = "BUY" if side > 0 else "SELL"
        log(
            f"[{symbol}] gap {cand.gap * 100:+.2f}% -> {action} {shares} @ {limit_price:.2f} "
            f"(stop {stop_price:.2f}, {STOP_ATR_MULT:g} ATR = {cand.atr:.2f})"
        )
        # Entry and disaster stop go out as one bracket: the stop is live at
        # IB the instant the entry fills.
        # With the auction exit the stop goes out in an explicit OCA group for the MOC to join.
        # Type 3 (reduce without block): IB rejects an MOC in a blocking group, and a group's
        # orders share one type (12-14: every MOC refused while the stop carried type 1).
        exits = {"oca_type": MOC_OCA_TYPE} if EXIT_MOC else {}
        exits |= self._be_exits(side, limit_price, shares, cand.atr, (ask - bid) / 2)
        result = await self.backend.enter_with_stop(
            symbol, action, shares, limit_price, stop_price, exits or None
        )
        if result is None:
            return False
        filled = result["filled"]
        if filled <= 0:
            log(f"[{symbol}] entry did not fill ({result.get('status')})")
            return False

        fill_price = float(result.get("avgFillPrice") or limit_price)
        log(f"[{symbol}] filled {filled} @ {fill_price:.2f} | stop @ {stop_price:.2f}")
        self.active[symbol] = ActivePosition(
            symbol=symbol,
            side=side,
            shares=filled,
            entry_price=fill_price,
            stop_price=stop_price,
            entry_time=now_ny(),
            last_market_price=fill_price,
            stop_id=result["stopOrderId"],
            oca_group=result.get("stopOcaGroup"),
        )
        return True

    @staticmethod
    def _be_exits(side: int, limit: float, shares: int, atr: float, spread_half: float) -> dict:
        """BE's adjustable-stop fields for the bracket (empty when off): at entry + BE_ATR x ATR
        the stop moves to break-even after all costs, priced off the limit (worst-case fill)."""
        if BE_ATR <= 0:
            return {}
        level = breakeven_stop(limit, side, shares, spread_half)
        trigger = round(limit + side * BE_ATR * atr, 2)
        if side * (trigger - level) <= 0:  # costs reach past the trigger: move once past them
            trigger = round(level + side * 0.01, 2)
        return {"stop_adjust_trigger_price": trigger, "stop_adjust_stop_price": level}

    # --- position management ---

    async def _basket(self) -> None:
        """BK: track the basket's net P&L; once armed, close every position when it gives back
        GAP_BASKET_GIVEBACK of its peak. Acts only on live data and a quote for every position."""
        if BASKET_GIVEBACK <= 0 or not self.active:
            return
        if self.basket_exit:
            await self._close_basket()
            return
        if not await self.backend.market_data_live():
            return
        net = 0.0
        for symbol, pos in self.active.items():
            one = net_open_pnl(pos, await self.backend.quote(symbol) or {})
            if one is None:
                return  # an unknown mark: no decision this cycle
            net += one
        risk = sum(p.risk for p in self.active.values())
        if self.basket_peak is None:
            if risk > 0 and net >= BASKET_ARM * risk:
                self.basket_peak = net
                log(f"basket armed: net {net:+.2f} >= {BASKET_ARM:g} x risk {risk:.2f}")
            return
        self.basket_peak = max(self.basket_peak, net)
        if net <= (1 - BASKET_GIVEBACK) * self.basket_peak:
            log(
                f"basket give-back: net {net:+.2f} <= {1 - BASKET_GIVEBACK:g} x peak "
                f"{self.basket_peak:+.2f}; closing {len(self.active)} position(s)"
            )
            self.basket_exit = True
            await self._close_basket()

    async def _close_basket(self) -> None:
        for pos in list(self.active.values()):
            await self.backend.cancel(pos.moc_id)
            pos.moc_id = None
            await self._close(pos, "basket give-back")

    async def _monitor(self, positions: dict[str, dict]) -> None:
        for symbol, pos in list(self.active.items()):
            port = positions.get(symbol)
            if port is None or (port.get("position") or 0) == 0:
                # Broker says flat: the stop (or a manual close) took us out.
                if (now_ny() - pos.entry_time).total_seconds() < ENTRY_SETTLE_SECONDS:
                    continue
                await self._handle_exit(pos, "stop")
                continue
            market_price = float(port.get("marketPrice") or 0.0)
            if market_price > 0:
                pos.last_market_price = market_price
            # With its market-on-close order sent, the auction takes it out.
            if not pos.moc_id and await self.backend.stop_failed(
                symbol, pos.side, pos.stop_price, market_price
            ):
                await self._close(pos, "stop-failed")

    async def _handle_exit(self, pos: ActivePosition, reason: str) -> None:
        # The closing fills when they are there (a SLD closes a long, a BOT a short); else an
        # estimate: the stop level for a stop, the last position price seen for a close. A close
        # just sent fills a moment later: the fills are waited for a few seconds (12-08: both
        # 15:55 lines were booked before their fills: $1.92 and $3.42 off).
        exit_side = "SLD" if pos.side > 0 else "BOT"
        filled = await fills.read_exit_fill(
            self.backend.executions, pos.symbol, ORDER_REF, exit_side, pos.shares, pos.entry_time
        )
        estimate = pos.stop_price if reason == "stop" else pos.last_market_price
        exit_price = filled or estimate or pos.entry_price
        realized = pos.side * (exit_price - pos.entry_price) * pos.shares
        self.daily_pnl += realized
        how = f"@ {exit_price:.2f} (fills)" if filled else f"~@ {exit_price:.2f} est."
        log(
            f"[{pos.symbol}] exited {how} realized={realized:+.2f} "
            f"({reason}) | dailyPnL={self.daily_pnl:+.2f}"
        )
        await self.backend.cancel(pos.stop_id)
        self.active.pop(pos.symbol, None)

    async def _send_mocs(self) -> None:
        """An MOC for each position that has none yet, in its stop's OCA group: the stop
        fills first and cancels it, or the auction fills it and cancels the stop. A position
        without a known group gets none (an MOC next to an unlinked stop could exit twice)
        and closes at FLATTEN_AT."""
        for symbol, pos in list(self.active.items()):
            if pos.moc_id is not None or not pos.oca_group:
                continue
            action = "SELL" if pos.side > 0 else "BUY"
            await self.backend.quote(symbol)  # an arrival quote for execq (see _flatten_all)
            result = await self.backend.place_on_close(
                symbol, action, pos.held, oca_group=pos.oca_group, oca_type=MOC_OCA_TYPE
            )
            status = (result or {}).get("status")
            if result and result.get("orderId") and status not in DEAD_ORDER_STATES:
                pos.moc_id = result["orderId"]
                log(f"[{symbol}] MOC {action} {pos.held} sent (OCA {pos.oca_group}, {status})")
            else:
                pos.oca_group = None  # no second try: it closes at FLATTEN_AT
                log(f"[{symbol}] MOC refused ({status}); closing at {FLATTEN_AT:%H:%M}")

    async def _moc_working(self, pos: ActivePosition) -> bool:
        if pos.moc_id is None:
            return False
        status = (await self.backend.order_status(pos.moc_id) or {}).get("status")
        if status in DEAD_ORDER_STATES:
            log(f"[{pos.symbol}] MOC {pos.moc_id} {status}; closing now")
            pos.moc_id = None
            return False
        return True

    async def _after_close(self) -> None:
        """Outside RTH: book what has gone flat, close whatever is still held. A position held
        after the close is one the auction left (MOC_SETTLE after the close), one whose MOC was
        cancelled, or one whose 15:55 close failed (its stop already cancelled; a DAY stop has
        expired anyway): its close is resent every cycle until a positions read shows it flat,
        overnight included, so nothing stays held unprotected. Only a read that answered counts:
        an unknown one (None) books and closes nothing."""
        if not self.active:
            return
        since = self._seconds_after_close()
        positions = await self.backend.positions_or_none()
        if positions is None:
            log("after-close positions read failed; retrying next cycle")
            return
        for symbol, pos in list(self.active.items()):
            port = positions.get(symbol)
            if (
                port is None
                or (port.get("position") or 0) == 0
                or await self.backend.exited(
                    symbol, pos.held, pos.stop_id, pos.moc_id, pos.close_id
                )
            ):
                await self._handle_exit(pos, "moc" if pos.moc_id is not None else "close")
                continue
            if pos.moc_id is not None:
                if since is not None and since < MOC_SETTLE:
                    continue  # the auction's fill may not have reached the positions yet
                log(f"[{symbol}] still held after the close; MOC {pos.moc_id} cancelled")
                await self.backend.cancel(pos.moc_id)
                pos.moc_id = None
            await self._close_after_hours(pos)

    @order_work
    async def _close_after_hours(self, pos: ActivePosition) -> None:
        """One close attempt outside RTH: a marketable limit (the backend's close) that may rest
        unfilled, so the position is booked only by a later read showing it flat. Nothing is sent
        while the market is CLOSED (weekend, holiday): the next session's first cycle resends."""
        if session(now_ny()) == "CLOSED":
            return
        if not await self._settle_last_close(pos):
            return
        await self.backend.cancel(pos.stop_id)
        pos.stop_id = None
        await self.backend.quote(pos.symbol)
        sent = await self.backend.close_symbol(pos.symbol, pos.side * pos.held)
        pos.close_id = self.backend.close_order.get(pos.symbol)
        log(
            f"[{pos.symbol}] after-hours close "
            + ("sent; booked once flat" if sent else self.backend.close_outcome(pos.symbol))
            + "; resent next cycle while held"
        )

    async def _settle_last_close(self, pos: ActivePosition) -> bool:
        """End the last after-hours close and count what it filled, so the next one asks only for
        the rest: with shares bought by hand in the account, asking for all of them again would
        sell those. False: nothing to send now (it closed the rest, or is still cancelling)."""
        if pos.close_id is None:
            return True
        order = await self.backend.order(pos.close_id)
        if order and order.get("status") not in ORDER_DONE_STATES:
            await self.backend.cancel_confirmed(pos.close_id)
            order = await self.backend.order(pos.close_id)
        if order is None:
            return True  # the backend no longer knows it (a restart): close what is held
        if order.get("status") not in ORDER_DONE_STATES:
            log(f"[{pos.symbol}] after-hours close {pos.close_id} still cancelling; next cycle")
            return False
        filled = int(order.get("filled") or 0)
        pos.close_id = None
        if filled:
            pos.closed = min(pos.shares, pos.closed + filled)
            self.backend.cap_owned(pos.symbol, pos.held)
            log(f"[{pos.symbol}] after-hours close filled {filled}; {pos.held} left")
        if pos.held:
            return True
        await self._handle_exit(pos, "close")
        return False

    async def _flatten_all(self, keep_moc: bool = False) -> None:
        # With keep_moc a position whose MOC still works is left to the closing auction.
        to_close = [
            p for p in self.active.values() if not (keep_moc and await self._moc_working(p))
        ]
        if not to_close:
            return
        log(f"end-of-day flatten: closing {len(to_close)} position(s)")
        for pos in to_close:
            await self.backend.cancel(pos.moc_id)
            pos.moc_id = None
            await self._close(pos, "eod-flatten")

    @order_work
    async def _close(self, pos: ActivePosition, reason: str) -> None:
        symbol = pos.symbol
        if await self.backend.exited(symbol, pos.held, pos.stop_id, pos.close_id):
            await self._handle_exit(pos, "stop")
            return
        if not await self._settle_last_close(pos):  # last night's, still held this morning
            return
        # Cancel-then-close: a live stop next to the closing order could
        # trade twice and flip the position.
        await self.backend.cancel(pos.stop_id)
        pos.stop_id = None
        # Read the quote first: the backend stamps an order's arrival quote only from a
        # line already streaming (app/core/orders/arrivals.py, 30 s linger), and at 15:55 none
        # is, so 16 of the 17 closes of 11-30..12-03 went out unmeasured by `execq`. The
        # read only measures: the close goes out whatever it returns.
        await self.backend.quote(symbol)
        if await self.backend.close_symbol(symbol, pos.side * pos.held):
            await self._handle_exit(pos, reason)
        else:
            log(f"[{symbol}] EOD close {self.backend.close_outcome(symbol)}; will retry next tick")

    # --- startup reconciliation ---

    async def _reconcile(self) -> None:
        """Adopt this algo's own positions after a restart, keeping the stop
        already working at the broker (never a second one).

        Whether today's entry pass ran comes back first: from the saved day
        state, else from the fills (one of the algo's own since DECISION_TIME
        today: the pass ran; earlier ones are last night's after-hours
        closes). Read here, before the first cycle, so the day's reset
        doesn't clear it."""
        self._reset_day_if_needed()
        if not self.entered_today:
            now = now_ny()
            execs = await self.backend.executions()
            since = datetime.combine(now.date(), DECISION_TIME, now.tzinfo)
            if fills.traded_today(execs or [], ORDER_REF, now, since=since):
                log("traded since the decision time today (fills): no second entry pass")
                self._mark_entered()
        positions = await self.backend.owned_positions_answered()
        if not positions:
            return
        self._mark_entered()  # today's entry pass already ran
        orders = [  # its own: one placed by hand protects other shares
            o for o in await self.backend.open_orders_answered() if o.get("orderRef") == ORDER_REF
        ]
        for symbol, item in positions.items():
            size = int(item.get("position") or 0)
            entry = float(item.get("avgCost") or item.get("marketPrice") or 0.0)
            if size == 0 or entry <= 0:
                continue
            side = 1 if size > 0 else -1
            exit_action = "SELL" if side > 0 else "BUY"
            stop = next(
                (
                    o
                    for o in orders
                    if o.get("symbol") == symbol
                    and str(o.get("action", "")).upper() == exit_action
                    and str(o.get("orderType", "")).upper().startswith("STP")
                ),
                None,
            )
            moc = next(
                (
                    o
                    for o in orders
                    if o.get("symbol") == symbol
                    and str(o.get("action", "")).upper() == exit_action
                    and str(o.get("orderType", "")).upper() == "MOC"
                ),
                None,
            )
            oca_group = None
            if stop:
                stop_id = stop.get("orderId")
                stop_price = float(stop.get("auxPrice") or stop.get("stopPrice") or 0.0)
                oca_group = stop.get("ocaGroup") if EXIT_MOC else None
            else:
                daily = await self.backend.history(symbol, "1 day", DAILY_BARS, use_rth=True)
                read = gap_and_atr(daily, now_ny().strftime("%Y%m%d"))
                width = STOP_ATR_MULT * read[1] if read else entry * 0.03
                stop_price = round(entry - side * width, 2)
                stop_id = await self.backend.place_stop(symbol, abs(size), stop_price, exit_action)
            self.active[symbol] = ActivePosition(
                symbol=symbol,
                side=side,
                shares=abs(size),
                entry_price=entry,
                stop_price=stop_price,
                entry_time=now_ny(),
                last_market_price=float(item.get("marketPrice") or entry),
                stop_id=stop_id,
                oca_group=oca_group,
                moc_id=moc.get("orderId") if moc else None,
            )
            log(
                f"[{symbol}] adopted {size:+d} @ {entry:.2f}; stop @ {stop_price:.2f}"
                + (" + MOC" if moc else "")
            )

    # --- main loop ---

    async def _cycle(self) -> None:
        self._reset_day_if_needed()
        if not is_rth(now_ny()):
            await self._after_close()
            return
        if self._time_to_flatten():
            await self._flatten_all(keep_moc=True)
            return
        if self._time_for_moc():
            await self._send_mocs()

        enter = self._entry_window() and not self.entered_today
        positions = await self.backend.positions_or_none() if self.active or enter else {}
        if positions is None:
            return  # unknown isn't flat: try again next cycle
        await self._monitor(positions)
        await self._basket()
        if enter:
            held = {s for s, p in positions.items() if (p.get("position") or 0) != 0}
            await self._enter_gappers(held)

    async def flatten_owned(self) -> None:
        """Close only the positions this algo holds (run_algo's flatten signal)."""
        await self._flatten_all()

    async def restore_stops(self, held: dict[str, float]) -> dict[str, str | None]:
        """A flatten that couldn't close: each position still held gets its disaster stop back
        (as entered), or keeps the one still working."""
        out: dict[str, str | None] = {}
        for symbol, shares in held.items():
            pos = self.active.get(symbol)
            if pos is None or shares == 0 or (shares > 0) != (pos.side > 0):
                out[symbol] = None
                continue
            action = "SELL" if pos.side > 0 else "BUY"
            out[symbol] = await self.backend.protect(
                symbol, int(abs(shares)), pos.stop_price, action
            )
        return out

    async def run(self) -> None:
        await self._reconcile()
        self._running = True
        log(
            f"algo running via {BACKEND_URL} | universe="
            + (
                f"top {UNIVERSE_TOP} of {','.join(scan_codes(UNIVERSE_SCANS))} "
                if UNIVERSE_SCANS
                else f"{','.join(SYMBOLS) if SYMBOLS else f'scanner top {SCAN_LIMIT}'} "
            )
            + f"top {TOP_N} gaps >= {MIN_GAP_PCT * 100:.1f}% at {DECISION_TIME:%H:%M} "
            f"notional=${NOTIONAL:.0f} stop={STOP_ATR_MULT:g} ATR "
            f"longs={'on' if ALLOW_LONG else 'off'} shorts={'on' if ALLOW_SHORT else 'off'}"
            + (" (not under Rule 201)" if SKIP_SSR_SHORTS and ALLOW_SHORT else "")
            + (f" exit=MOC at {MOC_AT:%H:%M}" if EXIT_MOC else "")
        )
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                log(f"cycle error: {e}")
            await asyncio.sleep(CYCLE_SECONDS)


def main() -> None:
    run_algo(GapContinuationAlgo(), log)


if __name__ == "__main__":
    main()
