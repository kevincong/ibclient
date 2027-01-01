"""Level 2 book math shared by the backend (the dashboard's order book) and the algos
(``utils.indicators`` re-exports it): one definition of the imbalance they trade on."""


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


def microprice(bids: list[dict], asks: list[dict]) -> float | None:
    """Stoikov's size-weighted mid at the touch, rows at the same price merged:
    (bid x ask size + ask x bid size) / (bid size + ask size). None for an empty,
    one-sided or crossed book."""
    if not bids or not asks:
        return None
    bid, ask = max(b["price"] for b in bids), min(a["price"] for a in asks)
    if bid >= ask:
        return None
    bid_size = sum(b["size"] for b in bids if b["price"] == bid)
    ask_size = sum(a["size"] for a in asks if a["price"] == ask)
    total = bid_size + ask_size
    return (bid * ask_size + ask * bid_size) / total if total > 0 else None
