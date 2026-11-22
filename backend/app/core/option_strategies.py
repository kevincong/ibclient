"""Option strategy catalog, regime → strategy mapping, and leg selection
(pure Python, no IB imports).

Every strategy is defined risk or long premium — no naked short calls. The
stock-holder strategies (covered call, protective put, collar) are built
around 100 shares per contract that the account must already hold; a
cash-secured put's risk is the cash to buy the shares.
Legs are described by a target |delta| (or ATM) and an expiry slot
(``front`` / ``back`` for calendars), so the same template works on any
underlying: strikes are picked from a quoted chain by the nearest delta.

Regime playbook (``recommend``), trend × volatility:

=================  ==================  ==================  ===================
trend              low IV              normal IV           high IV
=================  ==================  ==================  ===================
strong uptrend     long call           bull call spread    bull put spread
uptrend            bull call spread    bull call spread    bull put spread
range              call calendar       iron condor         iron condor
range + squeeze    long straddle       long strangle       iron condor
downtrend          bear put spread     bear put spread     bear call spread
strong downtrend   long put            bear put spread     bear call spread
=================  ==================  ==================  ===================

Cheap premium is bought (debit, long vega), rich premium sold (credit,
short vega); the trend picks the side, its strength how much directional
exposure to take.

For shares already held (``HOLDER_PLAYBOOK``, ``recommend(...)["with_shares"]``):
a strong uptrend keeps the shares unhedged, an up/range market with rich
premium sells covered calls, a downtrend buys a protective put when premium
is cheap and a collar (the call sale pays for the put) when it is not.
Shares held short are insured with a protective call (``shares_side=-1``;
the dashboard's Protect card offers it, the playbook doesn't pick it).
"""

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class LegSpec:
    action: str  # BUY / SELL
    right: str  # C / P
    delta: float | None  # target |delta|; None = at the money
    slot: str = "front"  # front / back (calendar back month)
    same_strike_as: int | None = None  # index of a leg whose strike this one reuses


@dataclass(frozen=True)
class Strategy:
    name: str
    title: str
    bias: str  # bullish / bearish / neutral / volatile
    premium: str  # debit / credit / even (collar)
    legs: tuple[LegSpec, ...]
    dte: int  # target days to (front) expiry
    back_dte: int | None = None  # calendar back-month target
    notes: str = ""
    # Built around 100 shares per contract held in the account (not bought
    # by the order); they're part of its risk profile.
    with_shares: bool = False
    shares_side: int = 1  # +1 = long shares held, -1 = shares held short


B, S = "BUY", "SELL"

STRATEGIES: dict[str, Strategy] = {
    s.name: s
    for s in (
        Strategy(
            "long_call",
            "Long call",
            "bullish",
            "debit",
            (LegSpec(B, "C", 0.60),),
            45,
            notes="Strong uptrend with cheap premium: in-the-money-ish call, uncapped upside.",
        ),
        Strategy(
            "long_put",
            "Long put",
            "bearish",
            "debit",
            (LegSpec(B, "P", 0.60),),
            45,
            notes="Strong downtrend with cheap premium: in-the-money-ish put.",
        ),
        Strategy(
            "bull_call_spread",
            "Bull call debit spread",
            "bullish",
            "debit",
            (LegSpec(B, "C", 0.60), LegSpec(S, "C", 0.30)),
            45,
            notes="Uptrend: capped upside for a lower, defined cost.",
        ),
        Strategy(
            "bear_put_spread",
            "Bear put debit spread",
            "bearish",
            "debit",
            (LegSpec(B, "P", 0.60), LegSpec(S, "P", 0.30)),
            45,
            notes="Downtrend: capped downside bet for a lower, defined cost.",
        ),
        Strategy(
            "bull_put_spread",
            "Bull put credit spread",
            "bullish",
            "credit",
            (LegSpec(S, "P", 0.30), LegSpec(B, "P", 0.15)),
            35,
            notes="Uptrend with rich premium: get paid while price holds above the short put.",
        ),
        Strategy(
            "bear_call_spread",
            "Bear call credit spread",
            "bearish",
            "credit",
            (LegSpec(S, "C", 0.30), LegSpec(B, "C", 0.15)),
            35,
            notes="Downtrend with rich premium: get paid while price stays below the short call.",
        ),
        Strategy(
            "iron_condor",
            "Iron condor",
            "neutral",
            "credit",
            (
                LegSpec(S, "P", 0.20),
                LegSpec(B, "P", 0.08),
                LegSpec(S, "C", 0.20),
                LegSpec(B, "C", 0.08),
            ),
            40,
            notes="Range with normal/rich premium: profit while price stays between the shorts.",
        ),
        Strategy(
            "iron_butterfly",
            "Iron butterfly",
            "neutral",
            "credit",
            (
                LegSpec(S, "C", None),
                LegSpec(S, "P", None, same_strike_as=0),
                LegSpec(B, "C", 0.15),
                LegSpec(B, "P", 0.15),
            ),
            30,
            notes="Pinned range with rich premium: max credit at the short strike.",
        ),
        Strategy(
            "long_straddle",
            "Long straddle",
            "volatile",
            "debit",
            (LegSpec(B, "C", None), LegSpec(B, "P", None, same_strike_as=0)),
            30,
            notes="Volatility squeeze with cheap premium: profit from a large move either way.",
        ),
        Strategy(
            "long_strangle",
            "Long strangle",
            "volatile",
            "debit",
            (LegSpec(B, "C", 0.30), LegSpec(B, "P", 0.30)),
            30,
            notes="Squeeze: cheaper than a straddle, needs a bigger breakout.",
        ),
        Strategy(
            "call_calendar",
            "Call calendar spread",
            "neutral",
            "debit",
            (LegSpec(S, "C", None), LegSpec(B, "C", None, slot="back", same_strike_as=0)),
            30,
            back_dte=60,
            notes="Quiet range with cheap premium: front month decays faster than the back.",
        ),
        Strategy(
            "put_calendar",
            "Put calendar spread",
            "neutral",
            "debit",
            (LegSpec(S, "P", None), LegSpec(B, "P", None, slot="back", same_strike_as=0)),
            30,
            back_dte=60,
            notes="Quiet range with cheap premium, put side.",
        ),
        Strategy(
            "cash_secured_put",
            "Cash-secured put",
            "bullish",
            "credit",
            (LegSpec(S, "P", 0.30),),
            35,
            notes="Get paid to wait for a lower entry: keep the premium, or buy the shares "
            "at the strike less the premium. Needs cash for 100 shares per contract.",
        ),
        Strategy(
            "covered_call",
            "Covered call",
            "neutral",
            "credit",
            (LegSpec(S, "C", 0.30),),
            35,
            notes="Income on shares held: sell an out-of-the-money call, capping the upside.",
            with_shares=True,
        ),
        Strategy(
            "protective_put",
            "Protective put",
            "bearish",
            "debit",
            (LegSpec(B, "P", 0.30),),
            45,
            notes="Insurance on shares held: losses below the put strike are capped.",
            with_shares=True,
        ),
        Strategy(
            "collar",
            "Collar",
            "bearish",
            "even",
            (LegSpec(B, "P", 0.25), LegSpec(S, "C", 0.25)),
            45,
            notes="Hedge shares held cheaply: the call sale pays for the put; upside capped.",
            with_shares=True,
        ),
        Strategy(
            "protective_call",
            "Protective call",
            "bullish",
            "debit",
            (LegSpec(B, "C", 0.30),),
            45,
            notes="Insurance on shares held short: losses above the call strike are capped.",
            with_shares=True,
            shares_side=-1,
        ),
    )
}

# For shares already held: trend -> volatility -> strategy (None = hold as is).
HOLDER_PLAYBOOK: dict[str, dict[str, str | None]] = {
    "strong_uptrend": {"low": None, "normal": None, "high": None},
    "uptrend": {"low": None, "normal": "covered_call", "high": "covered_call"},
    "range": {"low": "covered_call", "normal": "covered_call", "high": "covered_call"},
    "squeeze": {"low": "protective_put", "normal": "collar", "high": "collar"},
    "downtrend": {"low": "protective_put", "normal": "collar", "high": "collar"},
    "strong_downtrend": {"low": "protective_put", "normal": "protective_put", "high": "collar"},
}

# trend -> volatility -> (primary, alternatives)
PLAYBOOK: dict[str, dict[str, tuple[str, ...]]] = {
    "strong_uptrend": {
        "low": ("long_call", "bull_call_spread"),
        "normal": ("bull_call_spread", "long_call", "bull_put_spread"),
        "high": ("bull_put_spread", "bull_call_spread"),
    },
    "uptrend": {
        "low": ("bull_call_spread", "long_call"),
        "normal": ("bull_call_spread", "bull_put_spread"),
        "high": ("bull_put_spread", "bull_call_spread"),
    },
    "range": {
        "low": ("call_calendar", "put_calendar", "long_straddle"),
        "normal": ("iron_condor", "call_calendar"),
        "high": ("iron_condor", "iron_butterfly"),
    },
    "squeeze": {
        "low": ("long_straddle", "long_strangle", "call_calendar"),
        "normal": ("long_strangle", "long_straddle"),
        "high": ("iron_condor", "long_strangle"),
    },
    "downtrend": {
        "low": ("bear_put_spread", "long_put"),
        "normal": ("bear_put_spread", "bear_call_spread"),
        "high": ("bear_call_spread", "bear_put_spread"),
    },
    "strong_downtrend": {
        "low": ("long_put", "bear_put_spread"),
        "normal": ("bear_put_spread", "long_put", "bear_call_spread"),
        "high": ("bear_call_spread", "bear_put_spread"),
    },
}


def recommend(regime: dict) -> dict:
    """Strategy for a ``trend_regime.classify`` result."""
    key = "squeeze" if regime["trend"] == "range" and regime.get("squeeze") else regime["trend"]
    picks = PLAYBOOK[key][regime["volatility"]]
    primary = STRATEGIES[picks[0]]
    vol_word = {"low": "cheap", "normal": "fairly priced", "high": "rich"}[regime["volatility"]]
    trend_word = key.replace("_", " ")
    source = "implied" if regime.get("vol_rank_source") == "iv" else "realized"
    action = primary.notes.split(": ", 1)[-1]
    holder = HOLDER_PLAYBOOK[key][regime["volatility"]]
    return {
        "strategy": primary.name,
        "alternatives": list(picks[1:]),
        # The notes read "when it fits: what it does"; the regime sentence
        # already says when, so only the second half is appended.
        "rationale": f"{trend_word.capitalize()} with {vol_word} option premium (by {source} "
        f"volatility rank). {action[:1].upper()}{action[1:]}",
        # If the account already holds the shares (None = leave them unhedged).
        "with_shares": holder,
    }


# --- expiry and strike selection ---


def days_to(expiry: str, today: date) -> int:
    return (date(int(expiry[:4]), int(expiry[4:6]), int(expiry[6:8])) - today).days


def pick_expiry(
    expirations: list[str], target_dte: int, today: date, min_dte: int = 1, after: str | None = None
) -> str:
    """Expiration (YYYYMMDD) with DTE closest to ``target_dte``, at least
    ``min_dte`` away and, for a calendar's back month, later than ``after``."""
    candidates = [
        e for e in expirations if days_to(e, today) >= min_dte and (after is None or e > after)
    ]
    if not candidates:
        raise ValueError(f"No expiration at least {min_dte} days out")
    return min(candidates, key=lambda e: (abs(days_to(e, today) - target_dte), e))


def _nearest_atm(rows: list[dict], spot: float) -> float:
    return min({r["strike"] for r in rows}, key=lambda k: (abs(k - spot), k))


def _by_delta(rows: list[dict], right: str, target: float) -> dict | None:
    side = [r for r in rows if r["right"] == right and r.get("delta") is not None]
    if not side:
        return None
    return min(side, key=lambda r: (abs(abs(r["delta"]) - target), r["strike"]))


def select_legs(strategy: Strategy, chains: dict[str, list[dict]], spot: float) -> list[dict]:
    """Choose strikes for ``strategy`` from quoted option rows.

    ``chains`` maps a slot (``front`` / ``back``) to rows with ``expiry``,
    ``strike``, ``right`` and ``delta`` (signed). Returns one dict per leg
    (the chosen row plus ``action`` / ``ratio``). Spreads always get distinct
    strikes, with the long wing further out of the money than the short leg.
    """
    chosen: list[dict] = []
    for i, spec in enumerate(strategy.legs):
        rows = chains.get(spec.slot) or []
        # A later leg in another expiry reuses this leg's strike (calendars):
        # only strikes listed there too qualify, since back months often
        # trade on a coarser grid ($5 vs the front weekly's $1).
        for dep in strategy.legs[i + 1 :]:
            if dep.same_strike_as == i and dep.slot != spec.slot:
                shared = {
                    r["strike"] for r in chains.get(dep.slot) or [] if r["right"] == dep.right
                }
                rows = [r for r in rows if r["strike"] in shared]
        if spec.same_strike_as is not None:
            strike = chosen[spec.same_strike_as]["strike"]
            row = next(
                (r for r in rows if r["right"] == spec.right and r["strike"] == strike), None
            )
        elif spec.delta is None:
            atm = _nearest_atm(rows, spot) if rows else None
            row = next((r for r in rows if r["right"] == spec.right and r["strike"] == atm), None)
        else:
            row = _by_delta(rows, spec.right, spec.delta)
        if row is None:
            raise ValueError(f"No {spec.right} option found for leg {i + 1} of {strategy.name}")
        chosen.append({**row, "action": spec.action, "ratio": 1})

    _separate_strikes(strategy, chosen, chains)
    return chosen


def _separate_strikes(strategy: Strategy, legs: list[dict], chains: dict[str, list[dict]]) -> None:
    """Coarse strike grids can put both legs of a vertical (or a condor's
    wing and short) on one strike, which is no position at all. Move the leg
    with the smaller delta target one strike further out of the money."""
    for i, spec in enumerate(strategy.legs):
        for j in range(i):
            other = strategy.legs[j]
            if (
                spec.same_strike_as is not None
                or other.right != spec.right
                or spec.slot != other.slot
                or legs[i]["strike"] != legs[j]["strike"]
            ):
                continue

            # The leg further OTM is the one with the smaller |delta| target
            # (None = ATM counts as 0.5).
            def target(s):
                return 0.5 if s.delta is None else s.delta

            k = i if target(spec) <= target(other) else j
            row = legs[k]
            side = sorted(
                (r for r in chains[spec.slot] if r["right"] == spec.right),
                key=lambda r: r["strike"],
            )
            if row["right"] == "C":
                further = [r for r in side if r["strike"] > row["strike"]]
                nxt = further[0] if further else None
            else:
                further = [r for r in side if r["strike"] < row["strike"]]
                nxt = further[-1] if further else None
            if nxt is None:
                raise ValueError(f"Strike grid too coarse to build {strategy.name}")
            legs[k] = {**nxt, "action": row["action"], "ratio": row["ratio"]}
