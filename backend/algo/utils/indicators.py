"""Indicator math shared by the algos: EMA, Wilder's RSI and the
depth-weighted Level 2 book imbalance."""


def _price_levels(rows: list[dict], best_first_key, levels: int) -> list[float]:
    """Sizes of the best ``levels`` prices, merging rows at the same price:
    SMART depth lists a price once per exchange."""
    sizes: dict[float, float] = {}
    for row in rows:
        sizes[row["price"]] = sizes.get(row["price"], 0.0) + row["size"]
    return [sizes[p] for p in sorted(sizes, key=best_first_key)[:levels]]


def book_imbalance(
    bids: list[dict], asks: list[dict], levels: int = 5, decay: float = 0.6
) -> float | None:
    """Depth-weighted book imbalance in [-1, 1], positive when bids outweigh
    asks: (B - A) / (B + A), with level i weighted ``decay ** i`` so the touch
    dominates (Cont/Kukanov/Stoikov). None for an empty, one-sided or crossed
    book, which says nothing about pressure."""
    if not bids or not asks:
        return None
    if max(b["price"] for b in bids) >= min(a["price"] for a in asks):
        return None
    bid_depth = sum(
        size * decay**i for i, size in enumerate(_price_levels(bids, lambda p: -p, levels))
    )
    ask_depth = sum(
        size * decay**i for i, size in enumerate(_price_levels(asks, lambda p: p, levels))
    )
    total = bid_depth + ask_depth
    return (bid_depth - ask_depth) / total if total > 0 else None


def ema(values: list[float], period: int) -> float:
    k = 2 / (period + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def rsi(values: list[float], period: int) -> float:
    """Wilder's RSI over the close series. Returns 50 (neutral) if too short."""
    if len(values) <= period:
        return 50.0
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    seed = deltas[:period]
    avg_gain = sum(d for d in seed if d > 0) / period
    avg_loss = sum(-d for d in seed if d < 0) / period
    for d in deltas[period:]:
        gain = d if d > 0 else 0.0
        loss = -d if d < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)
