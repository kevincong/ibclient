"""Built-in strategies for ``python -m backtest daily``.

Each entry is a factory: keyword parameters (from ``--set NAME=VALUE``) in,
a ``Strategy`` out. Add a new idea here, with its schedule, then run it
against the baselines. ``hold:SYM`` and ``mix:SYM=W,...`` are baselines.
"""

from .daily import Context, Strategy


def hold(symbol: str) -> Strategy:
    """Buy and hold one symbol."""
    return lambda ctx: {symbol: 1.0}


def mix(weights: dict[str, float]) -> Strategy:
    """Fixed weights, rebalanced on the schedule (e.g. 60/40)."""
    return lambda ctx: dict(weights)


def equal_weight_members() -> Strategy:
    """Equal weight across the index members of each rebalance day (needs
    ``--universe``): the point-in-time baseline for cross-sectional ideas."""

    def strategy(ctx: Context) -> dict[str, float]:
        members = ctx.members
        return {s: 1 / len(members) for s in members} if members else {}

    return strategy


def tsmom(
    symbols: tuple[str, ...] = ("SPY", "EFA", "EEM", "IEF", "TLT", "GLD", "DBC", "VNQ"),
    lookback: int = 252,
    vol_days: int = 60,
    target_vol: float = 0.10,
    hurdle: str = "BIL",
) -> Strategy:
    """Time-series momentum (Moskowitz/Ooi/Pedersen 2012), long or flat:
    hold each symbol whose ``lookback``-day return beats ``hurdle``'s, at
    weight (target_vol / N) / its ``vol_days`` volatility; gross <= 100%.
    A symbol joins once it has the history (its weight is 0 before)."""

    def strategy(ctx: Context) -> dict[str, float]:
        bar = ctx.ret(hurdle, lookback) or 0.0
        out = {}
        for s in symbols:
            r, v = ctx.ret(s, lookback), ctx.vol(s, vol_days)
            if r is not None and v and r > bar:
                out[s] = (target_vol / len(symbols)) / v
        gross = sum(out.values())
        return {s: w / gross for s, w in out.items()} if gross > 1 else out

    return strategy


def dual_momentum(
    risk: tuple[str, ...] = ("SPY", "EFA"),
    defensive: str = "IEF",
    hurdle: str = "BIL",
    lookback: int = 252,
    margin: float = 0.005,
) -> Strategy:
    """The rule of ``algo/etf_dual_momentum_algo.py``: the risk symbol with
    the best ``lookback`` return, if it beats ``hurdle`` by ``margin``, else
    ``defensive``; a held symbol keeps its seat inside the margin. Run it
    with ``--schedule daily`` (the algo decides every day)."""

    def strategy(ctx: Context) -> dict[str, float]:
        returns = {s: ctx.ret(s, lookback) for s in (*risk, hurdle)}
        holding = ctx.state.get("holding")
        if any(r is None for r in returns.values()):
            return {holding: 1.0} if holding else {}
        winner = max(risk, key=lambda s: returns[s])
        if holding in risk and winner != holding and returns[winner] - returns[holding] < margin:
            winner = holding
        excess = returns[winner] - returns[hurdle]
        if excess > margin:
            target = winner
        elif excess < -margin:
            target = defensive
        else:
            target = holding or defensive
        ctx.state["holding"] = target
        return {target: 1.0}

    return strategy


def _before_today(ctx: Context, symbol: str, n: int) -> list[float] | None:
    """The ``n`` closes ending yesterday. Index closes such as VIX's print at
    16:15, after the 16:00 close a strategy trades at, so a signal from an
    index must be lagged one session."""
    window = ctx.closes(symbol, n + 1)
    return None if window is None else window[:-1]


def vix_term(
    asset: str = "SPY",
    safe: str = "BIL",
    front: str = "VIX",
    back: str = "VIX3M",
    threshold: float = 1.0,
    days: int = 1,
) -> Strategy:
    """VIX term-structure timing (Johnson 2017: contango = calm): hold
    ``asset`` while the ``days``-session mean of ``front`` / ``back`` up to
    yesterday is below ``threshold``, else ``safe``. Fetch the indexes with
    ``fetch --index VIX,VIX3M``; VIX3M starts 2009-08, VIX9D 2018. Before
    the signal exists it holds ``safe``. Run with ``--schedule daily``."""

    def strategy(ctx: Context) -> dict[str, float]:
        a, b = _before_today(ctx, front, days), _before_today(ctx, back, days)
        if a is None or b is None:
            return {safe: 1.0}
        ratio = sum(x / y for x, y in zip(a, b, strict=True)) / days
        return {asset: 1.0} if ratio < threshold else {safe: 1.0}

    return strategy


def vol_managed(
    asset: str = "SPY", safe: str = "BIL", vix: str = "VIX", target: float = 15.0
) -> Strategy:
    """Volatility-managed exposure (Moreira-Muir 2017, implied-vol version):
    ``asset`` weight min(1, ``target`` / yesterday's ``vix``), the rest in
    ``safe``. Run with ``--schedule daily``."""

    def strategy(ctx: Context) -> dict[str, float]:
        v = _before_today(ctx, vix, 1)
        if v is None or v[0] <= 0:
            return {safe: 1.0}
        w = min(1.0, target / v[0])
        return {asset: w, safe: 1.0 - w}

    return strategy


STRATEGIES = {
    "tsmom": tsmom,
    "dual_momentum": dual_momentum,
    "vix_term": vix_term,
    "vol_managed": vol_managed,
}

# Factory parameters that name symbols (so their bars get loaded).
SYMBOL_LISTS = ("symbols", "risk")
SYMBOL_NAMES = ("defensive", "hurdle", "asset", "safe", "front", "back", "vix")


def _value(text: str):
    if "," in text:
        return tuple(_value(t) for t in text.split(",") if t)
    for kind in (int, float):
        try:
            return kind(text)
        except ValueError:
            pass
    return text.upper() if text.isalnum() else text


def build(spec: str, params: list[str] | None = None) -> tuple[Strategy, list[str]]:
    """A ``STRATEGIES`` name (with ``NAME=VALUE`` params), ``hold:SPY``,
    ``mix:SPY=0.6,AGG=0.4`` or ``ew:members`` (needs a universe). Returns the strategy and the symbols it needs."""
    if spec == "ew:members":
        return equal_weight_members(), []
    if spec.startswith("hold:"):
        symbol = spec[5:].upper()
        return hold(symbol), [symbol]
    if spec.startswith("mix:"):
        weights = {}
        for part in spec[4:].split(","):
            symbol, _, w = part.partition("=")
            weights[symbol.upper()] = float(w)
        return mix(weights), list(weights)
    if spec not in STRATEGIES:
        raise SystemExit(
            f"unknown strategy {spec!r}: one of {', '.join(STRATEGIES)}, hold:, mix:, ew:members"
        )
    kwargs = {}
    for item in params or []:
        name, _, value = item.partition("=")
        kwargs[name] = _value(value)
    factory = STRATEGIES[spec]
    symbols = symbols_of(factory, kwargs)
    return factory(**kwargs), symbols


def symbols_of(factory, kwargs: dict) -> list[str]:
    """Every symbol a factory's parameters name (defaults included)."""
    import inspect

    out: list[str] = []
    for name, param in inspect.signature(factory).parameters.items():
        value = kwargs.get(name, param.default)
        if name in SYMBOL_LISTS and isinstance(value, str):
            value = (value,)
        if name in SYMBOL_LISTS:
            out.extend(value)
        elif name in SYMBOL_NAMES:
            out.append(value)
    return list(dict.fromkeys(out))
