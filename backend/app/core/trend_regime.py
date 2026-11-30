"""Market trend / volatility regime of one underlying (pure Python).

Options strategies are chosen on two axes:

- **Trend** — direction and strength from daily bars: close vs EMA20/EMA50,
  EMA20 slope, 20-day rate of change, and Wilder's ADX(14) with +DI/-DI.
  ADX ≥ 25 with an agreeing direction score is a *strong* trend; a weaker
  agreeing score with ADX ≥ 18 a *moderate* one; otherwise the stock is
  ranging.
- **Volatility** — how rich option premium is. IV rank (today's implied vol
  within its 1-year range, from IB's OPTION_IMPLIED_VOLATILITY history) when
  available, else the rank of 20-day realized vol. Rank ≥ 50 is *high*
  (favour selling premium), ≤ 25 *low* (favour buying it). A *squeeze* is a
  range whose short-term realized vol has compressed well below its
  longer-term level, which often precedes a breakout.

``classify`` turns the bars into those labels plus the numbers behind them;
``option_strategies.recommend`` maps the labels to a strategy.
"""

import math

TRADING_DAYS = 252
STRONG_ADX = 25.0
TREND_ADX = 18.0
HIGH_VOL_RANK = 50.0
LOW_VOL_RANK = 25.0
SQUEEZE_RATIO = 0.7  # HV10 / HV60 below this (and no trend) = compression
MIN_BARS = 60


def ema(values: list[float], period: int) -> list[float]:
    """Exponential moving average seeded with the first value."""
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


def realized_vol(closes: list[float], window: int) -> float | None:
    """Annualized standard deviation of the last ``window`` daily log returns."""
    if len(closes) < window + 1:
        return None
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - window, len(closes))]
    mean = sum(rets) / len(rets)
    var = sum((x - mean) ** 2 for x in rets) / (len(rets) - 1)
    return math.sqrt(var) * math.sqrt(TRADING_DAYS)


def adx(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> dict:
    """Wilder's ADX with +DI / -DI (latest values); None fields if too short."""
    n = len(closes)
    if n < 2 * period + 1:
        return {"adx": None, "plus_di": None, "minus_di": None}
    tr, pdm, mdm = [], [], []
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        pdm.append(up if up > down and up > 0 else 0.0)
        mdm.append(down if down > up and down > 0 else 0.0)
        tr.append(
            max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        )

    def wilder(xs):
        s = sum(xs[:period])
        out = [s]
        for x in xs[period:]:
            s = s - s / period + x
            out.append(s)
        return out

    atr, spdm, smdm = wilder(tr), wilder(pdm), wilder(mdm)
    pdi = [100 * p / a if a else 0.0 for p, a in zip(spdm, atr, strict=True)]
    mdi = [100 * m / a if a else 0.0 for m, a in zip(smdm, atr, strict=True)]
    dx = [100 * abs(p - m) / (p + m) if p + m else 0.0 for p, m in zip(pdi, mdi, strict=True)]
    value = sum(dx[:period]) / period
    for x in dx[period:]:
        value = (value * (period - 1) + x) / period
    return {"adx": value, "plus_di": pdi[-1], "minus_di": mdi[-1]}


def rank(series: list[float], current: float) -> dict:
    """Where ``current`` sits in ``series``: rank = position within the
    min..max range (0-100), percentile = share of values below it."""
    values = [v for v in series if v is not None and v == v and v > 0]
    if len(values) < 20:
        return {"rank": None, "percentile": None}
    lo, hi = min(values), max(values)
    r = 100 * (current - lo) / (hi - lo) if hi > lo else 50.0
    pct = 100 * sum(v < current for v in values) / len(values)
    return {"rank": round(max(0.0, min(100.0, r)), 1), "percentile": round(pct, 1)}


def _round(v, nd=4):
    return None if v is None else round(v, nd)


# A daily implied-vol print this many times above (or below 1/x) the median of the 10
# values before it is a bad print, not a regime: IB's QQQ bar of 2026-11-30 read 1.2592
# (open = high = low = close) after 0.31 the day before, a one-year median of 0.21 and
# options quoting ~0.27, which ranked QQQ's IV at 100 and called its volatility "high".
IV_JUMP = 2.5
IV_JUMP_LOOKBACK = 10


def clean_iv(history: list[float]) -> tuple[list[float], int]:
    """The usable implied-vol values (positive, finite, not a bad print) and how many
    prints were dropped as jumps."""
    kept: list[float] = []
    dropped = 0
    for v in history:
        if v is None or v != v or v <= 0:
            continue
        recent = sorted(kept[-IV_JUMP_LOOKBACK:])
        if len(recent) >= 5:
            m = recent[len(recent) // 2]
            if v > IV_JUMP * m or v < m / IV_JUMP:
                dropped += 1
                continue
        kept.append(v)
    return kept, dropped


def classify(bars: list[dict], iv_history: list[float] | None = None) -> dict:
    """Trend and volatility regime from daily bars (oldest first, dicts with
    ``high``/``low``/``close``) and an optional daily implied-vol series
    (annualized decimals, oldest first, last = current)."""
    bars = [b for b in bars if b.get("close") and b["close"] > 0]
    if len(bars) < MIN_BARS:
        raise ValueError(f"Need at least {MIN_BARS} daily bars to classify a regime")
    closes = [float(b["close"]) for b in bars]
    highs = [float(b["high"]) for b in bars]
    lows = [float(b["low"]) for b in bars]
    close = closes[-1]

    e20, e50 = ema(closes, 20), ema(closes, 50)
    slope20 = (e20[-1] / e20[-6] - 1) if len(e20) > 6 else 0.0  # 5-day EMA20 slope
    roc20 = close / closes[-21] - 1
    di = adx(highs, lows, closes)
    adx_v = di["adx"] or 0.0

    # Direction score in -5..+5: each signal votes +1 (up) / -1 (down).
    votes = [
        1 if close > e20[-1] else -1,
        1 if close > e50[-1] else -1,
        1 if e20[-1] > e50[-1] else -1,
        1 if slope20 > 0 else -1,
        1 if (di["plus_di"] or 0) > (di["minus_di"] or 0) else -1,
    ]
    score = sum(votes)
    direction = "up" if score > 0 else "down"
    if adx_v >= STRONG_ADX and abs(score) >= 4:
        trend = f"strong_{direction}trend"
    elif adx_v >= TREND_ADX and abs(score) >= 3:
        trend = f"{direction}trend"
    else:
        trend = "range"

    hv10, hv20, hv60 = (realized_vol(closes, w) for w in (10, 20, 60))
    hv_series = [realized_vol(closes[: i + 1], 20) for i in range(20, len(closes))]
    hv_rank = rank(hv_series, hv20) if hv20 else {"rank": None, "percentile": None}

    iv = None
    iv_rank = {"rank": None, "percentile": None}
    iv_dropped = 0
    if iv_history:
        clean, iv_dropped = clean_iv(iv_history)
        if clean:
            iv = clean[-1]
            iv_rank = rank(clean, iv)

    vol_rank = iv_rank["rank"] if iv_rank["rank"] is not None else hv_rank["rank"]
    if vol_rank is None:
        volatility = "normal"
    elif vol_rank >= HIGH_VOL_RANK:
        volatility = "high"
    elif vol_rank <= LOW_VOL_RANK:
        volatility = "low"
    else:
        volatility = "normal"

    squeeze = bool(
        trend == "range" and hv10 and hv60 and hv10 / hv60 < SQUEEZE_RATIO and adx_v < 20
    )

    return {
        "trend": trend,
        "direction_score": score,
        "volatility": volatility,
        "vol_rank_source": "iv" if iv_rank["rank"] is not None else "hv",
        "squeeze": squeeze,
        "close": close,
        "indicators": {
            "ema20": _round(e20[-1]),
            "ema50": _round(e50[-1]),
            "ema20_slope_5d": _round(slope20),
            "roc20": _round(roc20),
            "adx": _round(di["adx"], 2),
            "plus_di": _round(di["plus_di"], 2),
            "minus_di": _round(di["minus_di"], 2),
            "hv10": _round(hv10),
            "hv20": _round(hv20),
            "hv60": _round(hv60),
            "hv_rank": hv_rank["rank"],
            "iv": _round(iv),
            "iv_rank": iv_rank["rank"],
            "iv_percentile": iv_rank["percentile"],
            "iv_hv_ratio": _round(iv / hv20, 3) if iv and hv20 else None,
            "iv_bad_prints": iv_dropped,
        },
    }
