"""Options: chains, quotes with greeks, the underlying's trend/volatility
regime, regime-driven strategy selection, and multi-leg (combo) orders.

Flow for "pick a strategy from the market's character":

1. ``get_regime`` classifies the underlying from a year of daily bars and
   IB's implied-volatility history (``core.trend_regime``).
2. ``core.option_strategies.recommend`` maps trend × volatility to a
   defined-risk strategy (``recommend``).
3. ``build_strategy`` picks the expiry by target DTE, estimates which
   strikes sit near each leg's target delta (Black-Scholes at the current
   IV), quotes only those few contracts, then chooses strikes by IB's model
   delta and prices the position: net debit/credit, greeks, max profit/loss,
   breakevens and probability of profit (``core.option_math``).
4. ``place_strategy`` / ``place_legs_order`` send it as one IB combo (BAG)
   limit order — all legs fill together or not at all — or as a plain option
   order for a single leg. Combo limit prices are signed: positive = debit
   paid, negative = credit received.

Orders that would leave the account short calls not covered by long calls
(expiring no earlier) or by its shares — unlimited risk — are refused unless
the request opts in with ``allow_undefined_risk``. The check runs on the
position *after* the order, so closing or rolling legs and covered calls
against held shares pass. Stock-holder strategies (covered call, protective
put, collar) show the held shares in their risk profile.
"""

import logging
import math
import time
from contextlib import AsyncExitStack
from copy import copy
from datetime import datetime

from ib_async import ComboLeg, Contract, LimitOrder

from app.core import market_calendar
from app.core.errors import BadRequestError, MarketDataError, NotFoundError
from app.core.ib.contracts import contracts
from app.core.ib.ib_connection import ib_connection, ib_request
from app.core.ib.ib_numbers import has, num
from app.core.ib.market_data import lines, option_data
from app.core.ib.polling import poll_until
from app.core.market import option_math as om
from app.core.market import option_strategies as strategies
from app.core.market import trend_regime
from app.core.orders import day_loss
from app.core.orders.order_tags import tagged
from app.core.orders.price_ticks import OPTION_FALLBACK_INCREMENTS, round_to_increments
from app.services.market.market_service import DATA_TYPES, market_service, valid_price
from app.services.orders import order_verdict
from app.services.orders.order_service import WAIT_FILL_POLL, WAIT_FILL_TIMEOUT, order_service
from app.services.orders.position_service import position_service

log = logging.getLogger(__name__)

CHAIN_CACHE_SECONDS = 3600.0
REGIME_CACHE_SECONDS = 600.0
# Contracts subscribed at once while snapshotting a chain (IB's default
# budget is ~100 concurrent market-data lines, shared with everything else).
QUOTE_BATCH = 24
OPTION_SNAPSHOT_TIMEOUT = 2.5
# Listed strikes quoted on each side of a leg's estimated strike.
CANDIDATE_STRIKES = 2
_SIGN_REFERENCES = (("net_mid", "mid"), ("net_natural", "natural"), ("net_model", "model value"))
SHARED_STRIKE_CANDIDATES = 5  # each side, for legs sharing a strike across expiries
DEFAULT_IV = 0.35
# Re-screen a strategy's strikes at the quoted options' median IV when the screening
# IV is off from it by more than this share of it.
IV_RESCREEN_GAP = 0.5
MAX_QUOTE_CONTRACTS = 60
# A symbol whose history can't be read (new listing, no data permission) is
# not asked again for this long, so quotes don't wait on it every call.
REGIME_RETRY_SECONDS = 300.0
# Preview warnings.
WIDE_SPREAD_PCT = 0.25
SHORT_DTE = 7


def _years_to(expiry: str, now: datetime) -> float:
    """Years until 16:00 New York on the expiry date (equity option close)."""
    close = datetime(
        int(expiry[:4]), int(expiry[4:6]), int(expiry[6:8]), 16, 0, tzinfo=market_calendar.NY
    )
    return max(0.0, (close - now).total_seconds()) / (365.0 * 86400.0)


def _mid(row: dict) -> float | None:
    bid, ask = row.get("bid"), row.get("ask")
    if bid is not None and ask is not None and ask >= bid and ask > 0:
        return round((bid + ask) / 2, 4)
    return None


def _sign(action: str) -> int:
    return 1 if action == "BUY" else -1


def _touch(ticker) -> tuple[float | None, float | None]:
    """Bid / ask of an option ticker. IB sends -1 for "no bid/ask"; a $0
    bid is a real (worthless) bid, a $0 ask is not."""
    bid, ask = num(ticker.bid), num(ticker.ask)
    return (
        bid if bid is not None and bid >= 0 else None,
        ask if ask is not None and ask > 0 else None,
    )


class OptionService:
    def __init__(self) -> None:
        self._chain_cache: dict[str, tuple[float, dict]] = {}
        self._regime_cache: dict[str, tuple[float, dict]] = {}
        self._rule_cache: dict[int, list[tuple[float, float]]] = {}
        self._regime_failed: dict[str, float] = {}

    # --- chain ---

    async def get_chain(self, symbol: str, expiry: str | None = None) -> dict:
        """Expirations and strikes of the underlying's SMART-routed option
        class (the one whose trading class is the symbol itself, i.e. the
        standard monthlies/weeklies rather than adjusted deliverables).
        ``expiry``: ``strikes`` is that expiration's own grid."""
        chain = await self._chain(symbol)
        if expiry is None:
            return chain
        if expiry not in chain["expirations"]:
            raise BadRequestError(f"{symbol} has no {expiry} expiration")
        return chain | {"expiry": expiry, "strikes": await self._strikes_for(chain, expiry)}

    async def _chain(self, symbol: str) -> dict:
        cached = self._chain_cache.get(symbol)
        if cached and time.monotonic() - cached[0] < CHAIN_CACHE_SECONDS:
            return cached[1]
        stock = await contracts.stock(symbol)
        ib = ib_connection.get_ib()
        chains = await ib_request(
            ib.reqSecDefOptParamsAsync(stock.symbol, "", stock.secType, stock.conId),
            f"option chain for {symbol}",
        )
        smart = [c for c in chains or [] if c.exchange == "SMART"]
        if not smart:
            raise NotFoundError(f"No listed options for {symbol}")
        chain = next((c for c in smart if c.tradingClass == symbol), None) or max(
            smart, key=lambda c: len(c.expirations)
        )
        today = market_calendar.now_ny().date()
        result = {
            "symbol": symbol,
            "underlyingConId": stock.conId,
            "tradingClass": chain.tradingClass,
            "multiplier": chain.multiplier or "100",
            "expirations": sorted(
                e for e in chain.expirations if strategies.days_to(e, today) >= 0
            ),
            "strikes": sorted(float(k) for k in chain.strikes),
        }
        self._chain_cache[symbol] = (time.monotonic(), result)
        return result

    # --- quotes ---

    async def _strikes_for(self, chain: dict, expiry: str) -> list[float]:
        """The strike grid of one expiration; the chain's union of all
        expirations when IB can't tell (the lookup then costs some misses)."""
        try:
            listed = await contracts.expiry_strikes(
                chain["symbol"], expiry, chain["tradingClass"], chain["multiplier"]
            )
        except Exception as e:
            log.info("No strike list for %s %s (%s); using the chain's", chain["symbol"], expiry, e)
            listed = []
        return listed or chain["strikes"]

    async def _option_contracts(self, chain: dict, specs: list[tuple[str, float, str]]):
        found = await contracts.options(
            chain["symbol"], specs, chain["tradingClass"], chain["multiplier"]
        )
        return [(spec, c) for spec, c in zip(specs, found, strict=True) if c is not None]

    async def _snapshot(self, items, spot: float, fallback_iv: float) -> list[dict]:
        """Quote rows (bid/ask/greeks) for qualified option contracts, in
        batches so a chain read holds at most QUOTE_BATCH data lines. Delta
        falls back to Black-Scholes (IV from the mid, else ``fallback_iv``)
        when IB sends no model greeks, e.g. without an OPRA subscription."""
        now = market_calendar.now_ny()
        rows: list[dict] = []
        # A process with a small line allotment (an MCP server) reads a chain in
        # smaller batches rather than more lines than it may hold.
        size = max(1, min(QUOTE_BATCH, lines.limit - 2))
        for start in range(0, len(items), size):
            batch = items[start : start + size]
            async with AsyncExitStack() as stack:
                tickers = [await stack.enter_async_context(option_data.ticker(c)) for _, c in batch]

                def ready(tickers=tickers):
                    return all(
                        has(t.ask) and getattr(t, "modelGreeks", None) is not None for t in tickers
                    )

                await poll_until(ready, OPTION_SNAPSHOT_TIMEOUT)
                rows.extend(
                    self._row(spec, c, t, spot, fallback_iv, now)
                    for (spec, c), t in zip(batch, tickers, strict=True)
                )
        return rows

    @staticmethod
    def _row(spec, contract, ticker, spot, fallback_iv, now) -> dict:
        expiry, strike, right = spec
        bid, ask = _touch(ticker)
        last = num(ticker.last)
        greeks = getattr(ticker, "modelGreeks", None)
        und = num(getattr(greeks, "undPrice", None)) or spot
        t = _years_to(expiry, now)
        row = {
            "conId": contract.conId,
            "localSymbol": getattr(contract, "localSymbol", None) or None,
            "expiry": expiry,
            "strike": strike,
            "right": right,
            "bid": bid,
            "ask": ask,
            "last": last if last and last > 0 else None,
            "volume": num(getattr(ticker, "volume", None)),
            "data_type": DATA_TYPES.get(ticker.marketDataType, "unknown")
            if (bid is not None or ask is not None)
            else "none",
            "years": round(t, 6),
        }
        row["mid"] = _mid(row)
        row["spread_pct"] = (
            round((ask - bid) / row["mid"], 4) if row["mid"] and bid is not None and ask else None
        )
        iv = num(getattr(greeks, "impliedVol", None))
        delta = num(getattr(greeks, "delta", None))
        if greeks is not None and delta is not None:
            row |= {
                "iv": iv,
                "delta": delta,
                "gamma": num(greeks.gamma),
                "theta": num(greeks.theta),
                "vega": num(greeks.vega),
                "greeks_source": "ib",
            }
        else:
            if iv is None and row["mid"]:
                iv = om.implied_vol(row["mid"], und, strike, t, right)
            vol = iv or fallback_iv
            row |= {"iv": iv, **om.bs_greeks(und, strike, t, vol, right), "greeks_source": "model"}
        row["undPrice"] = und
        return row

    async def _spot_and_iv(self, symbol: str) -> tuple[float, float]:
        """Underlying price and an IV estimate for strike screening and model
        greeks: current implied vol, else 20-day realized vol, else
        DEFAULT_IV."""
        spot = await market_service.get_price(symbol)
        iv = None
        failed = self._regime_failed.get(symbol)
        if failed is None or time.monotonic() - failed >= REGIME_RETRY_SECONDS:
            try:
                regime = await self.get_regime(symbol)
                ind = regime["indicators"]
                iv = ind.get("iv") or ind.get("hv20")
            except Exception as e:  # history unavailable: still quote the chain
                log.info("No regime for %s (%s); using default IV", symbol, e)
                self._regime_failed[symbol] = time.monotonic()
        return spot, iv or DEFAULT_IV

    async def get_quotes(
        self,
        symbol: str,
        expiry: str | None = None,
        right: str = "both",
        strikes: list[float] | None = None,
        around: int = 6,
    ) -> dict:
        """Quotes and greeks for one expiry: the given ``strikes``, or the
        ``around`` listed strikes on each side of the spot price."""
        chain = await self.get_chain(symbol)
        today = market_calendar.now_ny().date()
        if expiry is None:
            expiry = strategies.pick_expiry(chain["expirations"], 30, today)
        elif expiry not in chain["expirations"]:
            raise BadRequestError(f"{symbol} has no {expiry} expiration")
        spot, iv = await self._spot_and_iv(symbol)
        if strikes:
            chosen = sorted(set(strikes))
        else:
            listed = await self._strikes_for(chain, expiry)
            idx = min(range(len(listed)), key=lambda i: abs(listed[i] - spot))
            chosen = listed[max(0, idx - around) : idx + around + 1]
        rights = ("C", "P") if right == "both" else (right,)
        specs = [(expiry, k, r) for k in chosen for r in rights]
        if len(specs) > MAX_QUOTE_CONTRACTS:
            raise BadRequestError(f"At most {MAX_QUOTE_CONTRACTS} contracts per request")
        rows = await self._snapshot(await self._option_contracts(chain, specs), spot, iv)
        return {
            "symbol": symbol,
            "expiry": expiry,
            "dte": strategies.days_to(expiry, today),
            "underlying_price": spot,
            "options": sorted(rows, key=lambda r: (r["strike"], r["right"])),
        }

    # --- regime ---

    async def get_regime(self, symbol: str) -> dict:
        """Trend and volatility character of the underlying (see
        ``core.trend_regime``) plus the strategy it calls for."""
        cached = self._regime_cache.get(symbol)
        if cached and time.monotonic() - cached[0] < REGIME_CACHE_SECONDS:
            return cached[1]
        stock = await contracts.stock(symbol)
        bars = await market_service.get_contract_history(stock, "1 day", "1 Y", use_rth=True)
        try:
            iv_bars = await market_service.get_contract_history(
                stock, "1 day", "1 Y", use_rth=True, what="OPTION_IMPLIED_VOLATILITY"
            )
            iv_history = [b["close"] for b in iv_bars]
        except Exception as e:
            log.info("No implied-vol history for %s: %s", symbol, e)
            iv_history = None
        try:
            regime = trend_regime.classify(bars, iv_history)
        except ValueError as e:
            raise MarketDataError(f"{symbol}: {e}") from e
        result = {"symbol": symbol, **regime, "recommendation": strategies.recommend(regime)}
        self._regime_cache[symbol] = (time.monotonic(), result)
        return result

    # --- strategy building ---

    @staticmethod
    def catalog() -> dict:
        return {
            "strategies": [
                {
                    "name": s.name,
                    "title": s.title,
                    "bias": s.bias,
                    "premium": s.premium,
                    "target_dte": s.dte,
                    "back_dte": s.back_dte,
                    "legs": [
                        {
                            "action": leg.action,
                            "right": leg.right,
                            "delta": leg.delta,
                            "expiry": leg.slot,
                        }
                        for leg in s.legs
                    ],
                    "notes": s.notes,
                    "with_shares": s.with_shares,
                    "shares_side": s.shares_side,
                }
                for s in strategies.STRATEGIES.values()
            ],
            "playbook": {
                trend: {vol: list(picks) for vol, picks in by_vol.items()}
                for trend, by_vol in strategies.PLAYBOOK.items()
            },
            "holder_playbook": strategies.HOLDER_PLAYBOOK,
        }

    @staticmethod
    def _candidate_strikes(spec, listed, spot, t, iv, width: int = CANDIDATE_STRIKES) -> set[float]:
        """Listed strikes around the one whose Black-Scholes delta (at the
        current IV) is nearest the leg's target, so only a handful of
        contracts per leg need quoting."""
        if spec.delta is None:
            idx = min(range(len(listed)), key=lambda i: abs(listed[i] - spot))
        else:
            idx = min(
                range(len(listed)),
                key=lambda i: abs(
                    abs(om.bs_delta(spot, listed[i], t, iv, spec.right)) - spec.delta
                ),
            )
        return set(listed[max(0, idx - width) : idx + width + 1])

    async def build_strategy(
        self,
        symbol: str,
        strategy: str = "auto",
        quantity: int = 1,
        dte: int | None = None,
        expiry: str | None = None,
        back_expiry: str | None = None,
        max_risk: float | None = None,
    ) -> dict:
        """Concrete legs, prices and risk for a catalog strategy (``auto`` =
        the one the current regime recommends). Nothing is ordered.
        ``max_risk`` (dollars) sizes the quantity: as many units as fit
        within that max loss."""
        built, _ = await self._build(symbol, strategy, quantity, dte, expiry, back_expiry, max_risk)
        return built

    async def _build(self, symbol, strategy, quantity, dte, expiry, back_expiry, max_risk=None):
        """``build_strategy`` plus the legs' qualified contracts, in leg order."""
        regime = None
        if strategy == "auto":
            regime = await self.get_regime(symbol)
            strategy = regime["recommendation"]["strategy"]
        spec = strategies.STRATEGIES.get(strategy)
        if spec is None:
            raise BadRequestError(f"Unknown strategy {strategy!r}")

        chain = await self.get_chain(symbol)
        now = market_calendar.now_ny()
        today = now.date()
        try:
            front = expiry or strategies.pick_expiry(chain["expirations"], dte or spec.dte, today)
            slots = {"front": front}
            if spec.back_dte:
                back_target = (
                    strategies.days_to(front, today) + (spec.back_dte - spec.dte)
                    if dte
                    else spec.back_dte
                )
                slots["back"] = back_expiry or strategies.pick_expiry(
                    chain["expirations"], back_target, today, after=front
                )
        except ValueError as e:
            raise BadRequestError(f"{symbol}: {e}") from e
        for e in slots.values():
            if e not in chain["expirations"]:
                raise BadRequestError(f"{symbol} has no {e} expiration")
        if spec.back_dte and slots["back"] <= slots["front"]:
            raise BadRequestError("back_expiry must be after the front expiry")

        spot, iv = await self._spot_and_iv(symbol)
        # Each leg is screened on its own expiration's strike grid. Legs
        # sharing one strike across expiries (calendars) need a strike both
        # months list, so look wider to reach the coarser month's grid.
        grids = {e: await self._strikes_for(chain, e) for e in set(slots.values())}
        shared = {i for i, leg in enumerate(spec.legs) if leg.same_strike_as is not None}
        shared |= {spec.legs[i].same_strike_as for i in shared}

        def screen(vol: float) -> set[tuple[str, float, str]]:
            out = set()
            for i, leg in enumerate(spec.legs):
                e = slots[leg.slot]
                width = SHARED_STRIKE_CANDIDATES if i in shared else CANDIDATE_STRIKES
                for k in self._candidate_strikes(
                    leg, grids[e], spot, _years_to(e, now), vol, width
                ):
                    out.add((e, k, leg.right))
            return out

        wanted = screen(iv)
        items = await self._option_contracts(chain, sorted(wanted))
        rows = await self._snapshot(items, spot, iv)
        # The screening IV is the underlying's (IB's implied-vol history, else realized
        # vol). When the quoted options' own IV is far from it, the screened strikes
        # sit nowhere near the target deltas (QQQ 2026-11-30: history 1.26 vs quoted
        # ~0.27 put a "0.60-delta" bear put spread leg 25% in the money): screen again
        # at the quoted IV and quote the strikes that adds.
        quoted = sorted(r["iv"] for r in rows if r.get("iv"))
        if quoted:
            quoted_iv = quoted[len(quoted) // 2]
            if abs(quoted_iv - iv) > IV_RESCREEN_GAP * quoted_iv:
                log.info(
                    "%s: screening IV %.2f vs quoted %.2f: screening again", symbol, iv, quoted_iv
                )
                iv = quoted_iv
                more = screen(iv) - wanted
                if more:
                    extra = await self._option_contracts(chain, sorted(more))
                    items = [*items, *extra]
                    rows = [*rows, *await self._snapshot(extra, spot, iv)]
        by_slot = {slot: [r for r in rows if r["expiry"] == e] for slot, e in slots.items()}
        try:
            legs = strategies.select_legs(spec, by_slot, spot)
        except ValueError as e:
            raise MarketDataError(f"{symbol}: {e}") from e

        mult = float(chain["multiplier"] or 100)
        shares = self._shares_held(symbol) if spec.with_shares else 0.0

        def price(qty):
            # Stock-holder strategies carry their shares (one contract's worth
            # per unit) at today's price, so the profile is the hedged whole.
            return self._price_position(
                symbol,
                legs,
                qty,
                spot,
                iv,
                chain["multiplier"],
                stock_units=spec.shares_side if spec.with_shares else 0,
            )

        result = price(quantity)
        if max_risk is not None:
            per_unit = (result["risk"] or {}).get("max_loss")
            if not per_unit:
                raise BadRequestError(
                    f"{spec.name}: no defined max loss from current quotes to size by max_risk"
                )
            quantity = math.floor(max_risk / per_unit + 1e-9)
            if quantity < 1:
                raise BadRequestError(
                    f"A ${max_risk:,.0f} risk budget is below one unit's max loss (${per_unit:,.0f})"
                )
            result = price(quantity)
        if spec.with_shares:
            result["shares_held"] = shares
            if shares * spec.shares_side < quantity * mult:
                side = "short" if spec.shares_side < 0 else "held"
                result["warnings"].append(
                    f"{spec.title} assumes {quantity * mult:g} {symbol} shares {side}; "
                    f"the account holds {shares:g}"
                )
        result |= {
            "strategy": spec.name,
            "title": spec.title,
            "bias": spec.bias,
            "notes": spec.notes,
            "expiries": slots,
        }
        if regime is not None:
            result["regime"] = {
                k: regime[k] for k in ("trend", "volatility", "squeeze", "recommendation")
            }
        by_con = {c.conId: c for _, c in items}
        return result, [by_con[leg["conId"]] for leg in legs]

    async def recommend(self, symbol: str, quantity: int = 1, dte: int | None = None) -> dict:
        """Regime analysis plus the recommended strategy, built and priced."""
        regime = await self.get_regime(symbol)
        built = await self.build_strategy(
            symbol, regime["recommendation"]["strategy"], quantity, dte
        )
        return {"regime": regime, "proposal": built}

    def _price_position(
        self,
        symbol,
        legs: list[dict],
        quantity: int,
        spot: float,
        iv: float,
        multiplier,
        stock_units: float = 0,
    ) -> dict:
        """Net mid / natural prices, position greeks, the expiry risk profile
        and warnings for quoted legs (rows with ``action`` and ``ratio``).
        ``stock_units`` adds held shares (contract-sized units per strategy
        unit, at ``spot``) to the greeks and profile — never to the prices,
        since they aren't part of the order."""
        mult = float(multiplier or 100)
        quoted = all(leg.get("mid") is not None for leg in legs)
        net_mid = sum(_sign(l["action"]) * l["ratio"] * l["mid"] for l in legs) if quoted else None
        natural_ok = all(
            (l.get("ask") if l["action"] == "BUY" else l.get("bid")) is not None for l in legs
        )
        net_natural = (
            sum(
                _sign(l["action"]) * l["ratio"] * (l["ask"] if l["action"] == "BUY" else l["bid"])
                for l in legs
            )
            if natural_ok
            else None
        )
        # Black-Scholes value of the position: tells debit from credit when
        # the legs aren't quoted (closed market), for the limit's sign check.
        model = [
            _sign(l["action"])
            * l["ratio"]
            * om.bs_price(
                l.get("undPrice") or spot, l["strike"], l["years"], l.get("iv") or iv, l["right"]
            )
            for l in legs
        ]
        net_model = sum(model)
        if abs(net_model) < max(0.10, 0.05 * sum(abs(v) for v in model)):
            net_model = None  # too close to even to call (e.g. a collar)
        greeks = {
            g: round(
                sum(_sign(l["action"]) * l["ratio"] * (l.get(g) or 0.0) for l in legs)
                * mult
                * quantity,
                4,
            )
            for g in ("delta", "gamma", "theta", "vega")
        }
        greeks["delta"] = round(greeks["delta"] + stock_units * mult * quantity, 4)
        profile = None
        if quoted:
            om_legs = [
                om.Leg(
                    l["right"],
                    l["strike"],
                    _sign(l["action"]) * l["ratio"],
                    l["mid"],
                    l["years"],
                    l.get("iv"),
                )
                for l in legs
            ]
            if stock_units:
                om_legs.append(om.Leg("S", 0.0, stock_units, spot, 0.0))
            profile = om.risk_profile(om_legs, spot, vol=iv, multiplier=mult)
            for key in ("max_profit", "max_loss"):
                if profile[key] is not None:
                    profile[f"{key}_total"] = round(profile[key] * quantity, 2)
        return {
            "symbol": symbol,
            "underlying_price": spot,
            "quantity": quantity,
            "multiplier": mult,
            "legs": [
                {
                    k: l.get(k)
                    for k in (
                        "action",
                        "ratio",
                        "right",
                        "strike",
                        "expiry",
                        "conId",
                        "localSymbol",
                        "bid",
                        "ask",
                        "mid",
                        "iv",
                        "delta",
                        "greeks_source",
                        "data_type",
                    )
                }
                for l in legs
            ],
            # Signed per-unit premium: + debit paid, - credit received.
            "net_mid": None if net_mid is None else round(net_mid, 4),
            "net_natural": None if net_natural is None else round(net_natural, 4),
            # Model estimate (None when near even); only a sanity reference.
            "net_model": None if net_model is None else round(net_model, 4),
            "position_greeks": greeks,
            "risk": profile,
            "live": all(l.get("data_type") == "live" for l in legs),
            "warnings": self._warnings(legs, quoted),
        }

    @staticmethod
    def _warnings(legs: list[dict], quoted: bool) -> list[str]:
        """What a trader should know before sending this: stale or missing
        quotes, wide markets, model-only greeks, imminent expiry."""
        out = []
        if not quoted:
            out.append("Some legs have no two-sided quote: pass limit_price to place")
        stale = sorted({l["data_type"] for l in legs if l.get("data_type") not in ("live", None)})
        if stale:
            out.append(f"Option quotes are not live ({', '.join(stale)})")
        for l in legs:
            mid, bid, ask = l.get("mid"), l.get("bid"), l.get("ask")
            if mid and bid is not None and ask and (ask - bid) / mid > WIDE_SPREAD_PCT:
                out.append(
                    f"{l.get('localSymbol') or l['strike']}: wide market "
                    f"{bid:g}/{ask:g} ({(ask - bid) / mid:.0%} of mid)"
                )
        if any(l.get("greeks_source") == "model" for l in legs):
            out.append("No IB model greeks (options data subscription?): deltas are estimates")
        years = min((l["years"] for l in legs if l.get("years") is not None), default=None)
        if years is not None and years * 365 < SHORT_DTE:
            out.append(f"Front expiry is {years * 365:.1f} days away: high gamma / assignment risk")
        return out

    @staticmethod
    def _shares_held(symbol: str) -> float:
        ib = ib_connection.get_ib()
        return sum(
            num(p.position) or 0.0
            for p in ib.positions()
            if p.contract.symbol == symbol and p.contract.secType == "STK"
        )

    def _uncovered_after(self, symbol, legs, contracts_, quantity, multiplier) -> bool:
        """Would the account be short calls without cover once this order
        fills? Existing option positions and shares on the underlying count,
        so closes, rolls and covered calls pass. An account already short
        uncovered calls is only blocked from selling more."""
        ib = ib_connection.get_ib()
        now = market_calendar.now_ny()
        mult = float(multiplier or 100)
        book: dict[int, list] = {}
        stock = 0.0
        for p in ib.positions():
            c = p.contract
            held = num(p.position) or 0.0
            if c.symbol != symbol or not held:
                continue
            if c.secType == "STK":
                stock += held
            elif c.secType == "OPT" and c.right:
                expiry = c.lastTradeDateOrContractMonth
                entry = book.setdefault(c.conId, [c.right[0], 0.0, _years_to(expiry, now)])
                entry[1] += held

        def calls(entries):
            return [(r, q, t) for r, q, t in entries if r == "C"] + [("S", stock / mult, 0.0)]

        before = om.uncovered_calls(calls(book.values()))
        after_book = {k: list(v) for k, v in book.items()}
        for c, l in zip(contracts_, legs, strict=True):
            entry = after_book.setdefault(c.conId, [l["right"], 0.0, _years_to(l["expiry"], now)])
            entry[1] += _sign(l["action"]) * l["ratio"] * quantity
        after = om.uncovered_calls(calls(after_book.values()))
        sells_calls = any(l["right"] == "C" and l["action"] == "SELL" for l in legs)
        return after and (not before or sells_calls)

    # --- ordering ---

    async def _increments(self, contract) -> list[tuple[float, float]]:
        rule = contracts.option_market_rule(contract)
        if rule is None:
            return list(OPTION_FALLBACK_INCREMENTS)
        if rule not in self._rule_cache:
            ib = ib_connection.get_ib()
            try:
                incs = await ib_request(ib.reqMarketRuleAsync(rule), f"market rule {rule}")
            except Exception as e:
                incs, why = None, str(e)
            else:
                # ib_async gives this request a fixed 1 s and answers None when IB is
                # slower: a fallback for now, never cached, so the next order asks again.
                why = "no answer within ib_async's 1 s limit" if incs is None else "no increments"
            if not incs:
                log.warning("Market rule %s unavailable (%s): fallback increments", rule, why)
                return list(OPTION_FALLBACK_INCREMENTS)
            self._rule_cache[rule] = [(i.lowEdge, i.increment) for i in incs]
        return self._rule_cache[rule]

    async def _coarsest(self, contracts_: list) -> list[tuple[float, float]]:
        """The strictest ladder among the legs: a price valid on it is valid
        on every leg's ladder (penny steps divide nickel/dime steps)."""
        ladders = [await self._increments(c) for c in contracts_]

        def step_at(ladder, price):
            return next((inc for lo, inc in reversed(sorted(ladder)) if price >= lo), ladder[0][1])

        edges = sorted({lo for ladder in ladders for lo, _ in ladder})
        return [(lo, max(step_at(ladder, lo) for ladder in ladders)) for lo in edges]

    def _resolve_limit(self, priced: dict, price_mode: str, limit_price: float | None) -> float:
        quoted = priced["net_mid"] if price_mode == "mid" else priced["net_natural"]
        if limit_price is None:
            if quoted is None:
                raise MarketDataError(
                    f"{priced['symbol']}: no two-sided option quotes to price the order; "
                    "pass limit_price"
                )
            return quoted
        # Without quotes (closed market) the model value still tells a debit
        # from a credit, so the check doesn't depend on the session.
        reference, source = next(
            ((priced.get(k), label) for k, label in _SIGN_REFERENCES if priced.get(k)),
            (None, None),
        )
        if reference and abs(reference) > 0.05 and (reference > 0) != (limit_price > 0):
            kind = "debit (+)" if reference > 0 else "credit (-)"
            raise BadRequestError(
                f"limit_price {limit_price:+g} has the wrong sign: this position is a {kind} "
                f"({source} {reference:+g}). Use + for a debit, - for a credit."
            )
        return limit_price

    async def _place(
        self,
        priced: dict,
        contracts_: list,
        quantity: int,
        price_mode: str,
        limit_price: float | None,
        tif: str,
        wait_fill: bool,
        allow_undefined_risk: bool,
    ) -> dict:
        legs = priced["legs"]
        if not allow_undefined_risk and self._uncovered_after(
            priced["symbol"], legs, contracts_, quantity, priced["multiplier"]
        ):
            raise BadRequestError(
                "This order leaves short calls uncovered (unlimited risk): no long call "
                "expiring as late and no shares cover them. Pass allow_undefined_risk=true "
                "to place it anyway"
            )
        net = self._resolve_limit(priced, price_mode, limit_price)
        ladder = await self._coarsest(contracts_)
        ib = ib_connection.order_ib()
        day_loss.refuse_new(
            ib,
            [
                (c, l["action"], l["ratio"] * quantity)
                for c, l in zip(contracts_, legs, strict=True)
            ],
        )
        symbol = priced["symbol"]

        if len(legs) == 1:
            # One option: a plain order for ratio × quantity contracts, priced
            # per contract. Paying up rounds up, selling rounds down: never
            # less marketable.
            leg = legs[0]
            contract = contracts_[0]
            action = leg["action"]
            price = round_to_increments(
                abs(net) / leg["ratio"],
                ladder,
                "up" if action == "BUY" else "down",
                floor_tick=True,
            )
            quantity *= leg["ratio"]
            order = LimitOrder(action, quantity, price, tif=tif)
            signed = price * _sign(action)
        else:
            contract = Contract(
                symbol=symbol,
                secType="BAG",
                currency="USD",
                exchange="SMART",
                comboLegs=[
                    ComboLeg(conId=c.conId, ratio=l["ratio"], action=l["action"], exchange="SMART")
                    for c, l in zip(contracts_, legs, strict=True)
                ],
            )
            # A BAG order BUYs the legs as defined; its limit is the signed
            # net premium (negative = credit). Round up: never less marketable.
            signed = round_to_increments(net, ladder, "up")
            if signed == 0:
                raise BadRequestError("Net limit price rounds to 0; pass limit_price")
            order = LimitOrder("BUY", quantity, signed, tif=tif)
            action = "BUY"

        trade = ib.placeOrder(contract, tagged(order))
        if wait_fill:
            await poll_until(trade.isDone, WAIT_FILL_TIMEOUT, WAIT_FILL_POLL)
        session = market_calendar.session(market_calendar.now_ny())
        return {
            "orderId": trade.order.orderId,
            "symbol": symbol,
            "secType": contract.secType,
            "action": action,
            "quantity": quantity,
            "limitPrice": signed,
            "priceMode": "limit" if limit_price is not None else price_mode,
            "tif": tif,
            "status": trade.orderStatus.status,
            "filled": float(trade.orderStatus.filled or 0),
            "avgFillPrice": float(trade.orderStatus.avgFillPrice or 0.0),
            "session": session,
            "warning": None
            if session == "RTH"
            else "Equity options trade in regular hours only; the order works from the open",
            "position": priced,
        }

    async def place_strategy(
        self,
        symbol: str,
        strategy: str = "auto",
        quantity: int = 1,
        dte: int | None = None,
        expiry: str | None = None,
        back_expiry: str | None = None,
        price_mode: str = "mid",
        limit_price: float | None = None,
        tif: str = "DAY",
        wait_fill: bool = False,
        max_risk: float | None = None,
        allow_undefined_risk: bool = False,
    ) -> dict:
        """Build a catalog strategy from fresh quotes and send it as one order
        (the shares of a stock-holder strategy are not bought)."""
        built, found = await self._build(
            symbol, strategy, quantity, dte, expiry, back_expiry, max_risk
        )
        return await self._place(
            built,
            found,
            built["quantity"],
            price_mode,
            limit_price,
            tif,
            wait_fill,
            allow_undefined_risk,
        )

    async def price_legs(self, symbol: str, legs: list[dict], quantity: int = 1):
        """Quote and price explicit legs (dicts with expiry/strike/right/
        action/ratio); returns (priced position, qualified contracts)."""
        chain = await self.get_chain(symbol)
        specs = [(l["expiry"], float(l["strike"]), l["right"]) for l in legs]
        found = await contracts.options(symbol, specs, chain["tradingClass"], chain["multiplier"])
        missing = [f"{e} {k:g}{r}" for (e, k, r), c in zip(specs, found, strict=True) if c is None]
        if missing:
            raise NotFoundError(f"{symbol}: no such option(s): {', '.join(missing)}")
        if len({c.conId for c in found}) != len(found):
            raise BadRequestError("Each leg must be a different option contract")
        spot, iv = await self._spot_and_iv(symbol)
        rows = await self._snapshot(list(zip(specs, found, strict=True)), spot, iv)
        quoted = [
            {**row, "action": l["action"], "ratio": l["ratio"]}
            for row, l in zip(rows, legs, strict=True)
        ]
        priced = self._price_position(symbol, quoted, quantity, spot, iv, chain["multiplier"])
        return priced, found

    async def place_legs_order(
        self,
        symbol: str,
        legs: list[dict],
        quantity: int = 1,
        price_mode: str = "mid",
        limit_price: float | None = None,
        tif: str = "DAY",
        wait_fill: bool = False,
        allow_undefined_risk: bool = False,
    ) -> dict:
        priced, found = await self.price_legs(symbol, legs, quantity)
        return await self._place(
            priced, found, quantity, price_mode, limit_price, tif, wait_fill, allow_undefined_risk
        )

    # --- positions ---

    def get_positions(self) -> list[dict]:
        """Option positions with contract terms and days to expiry."""
        ib = ib_connection.get_ib()
        today = market_calendar.now_ny().date()
        rows = []
        for item in ib.portfolio():
            c = item.contract
            if c.secType != "OPT":
                continue
            expiry = c.lastTradeDateOrContractMonth
            rows.append(
                {
                    "account": item.account,
                    "symbol": c.symbol,
                    "conId": c.conId,
                    "localSymbol": c.localSymbol,
                    "expiry": expiry,
                    "dte": strategies.days_to(expiry, today) if expiry else None,
                    "strike": c.strike,
                    "right": c.right,
                    "multiplier": c.multiplier,
                    "position": num(item.position),
                    "avgCost": num(item.averageCost),
                    "marketPrice": num(item.marketPrice),
                    "marketValue": num(item.marketValue),
                    "unrealizedPNL": num(item.unrealizedPNL),
                    "realizedPNL": num(item.realizedPNL),
                }
            )
        rows.sort(key=lambda r: (r["symbol"], r["expiry"] or "", r["strike"], r["right"]))
        return rows

    async def close_position(
        self, con_id: int, price_mode: str = "natural", limit_price: float | None = None
    ) -> dict:
        """Close one option position (whole contracts) with a limit order:
        at the touch (``natural``: sell at the bid, buy at the ask), the
        ``mid``, or an explicit per-contract premium. Resting orders on the
        exit side (e.g. a stop on the option) are cancelled first."""
        ib = ib_connection.order_ib()
        position = next(
            (
                p
                for p in ib.positions()
                if p.contract.conId == con_id and p.contract.secType == "OPT" and num(p.position)
            ),
            None,
        )
        if position is None:
            raise NotFoundError(f"No option position with conId {con_id}")
        async with position_service.close_lock(con_id):
            return await self._close_option(position, price_mode, limit_price)

    @staticmethod
    def _refuse_under_working_combo(ib, position) -> None:
        """A 400 while a working combo (BAG) order includes this leg. The exit-side cancel
        matches orders on the leg's own conId only, so a combo close and a leg close could
        both fill and over-close the leg into the reverse position; cancelling the combo here
        would change its other legs too, so that is left to the caller."""
        con_id = position.contract.conId
        combos = [
            t
            for t in ib.openTrades()
            if t.contract.secType == "BAG"
            and any(leg.conId == con_id for leg in (t.contract.comboLegs or []))
            and (not t.order.account or t.order.account == position.account)
        ]
        if combos:
            ids = ", ".join(str(t.order.orderId) for t in combos)
            raise BadRequestError(
                f"{position.contract.localSymbol or con_id}: not closed, working combo order(s) "
                f"{ids} include this leg; cancel the combo first, or close it as a combo "
                "(POST /options/order with the reversed legs)"
            )

    async def _close_option(self, position, price_mode: str, limit_price: float | None) -> dict:
        ib = ib_connection.order_ib()
        con_id = position.contract.conId
        await order_service.refresh_open_orders(strict=True)  # as a stock close
        self._refuse_under_working_combo(ib, position)
        cancelled = await position_service.cancel_resting_exits(position)
        qty = position_service.live_quantity(position)  # as it stands now (see _close)
        if not qty:
            return {"conId": con_id, "status": "AlreadyFlat", "cancelledOrders": cancelled}
        action = "SELL" if qty > 0 else "BUY"
        quantity = math.floor(abs(qty) + 1e-9)
        contract = copy(position.contract)
        contract.exchange = "SMART"
        # Qualify through the cache too: that records the contract's market
        # rule (price ladder) for rounding the limit.
        await contracts.options(
            contract.symbol,
            [(contract.lastTradeDateOrContractMonth, contract.strike, contract.right)],
            contract.tradingClass or "",
            contract.multiplier or "100",
        )

        if limit_price is None:
            async with option_data.ticker(contract) as t:
                await poll_until(lambda: valid_price(t.bid) or valid_price(t.ask), 2.0)
                bid, ask = _touch(t)
            if price_mode == "mid" and bid is not None and ask:
                price = (bid + ask) / 2
            else:
                price = bid if action == "SELL" else ask
            if price is None:
                raise MarketDataError(
                    f"No option quote to price the close of {contract.localSymbol}"
                )
        else:
            price = limit_price
        ladder = await self._increments(contract)
        price = round_to_increments(
            price, ladder, "down" if action == "SELL" else "up", floor_tick=True
        )
        order = LimitOrder(action, quantity, price)
        order.account = position.account
        trade = ib.placeOrder(contract, tagged(order))
        await order_verdict.require_accepted(trade, contract.localSymbol or str(con_id), cancelled)
        return {
            "orderId": trade.order.orderId,
            "conId": con_id,
            "symbol": contract.symbol,
            "localSymbol": contract.localSymbol,
            "action": action,
            "quantity": quantity,
            "limitPrice": price,
            "status": trade.orderStatus.status,
            "cancelledOrders": cancelled,
        }


option_service = OptionService()
