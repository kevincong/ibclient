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


STRATEGIES = {"tsmom": tsmom, "dual_momentum": dual_momentum}


def _value(text: str):
    if "," in text:
        return tuple(_value(t) for t in text.split(",") if t)
    for kind in (int, float):
        try:
            return kind(text)
        except ValueError:
            pass
    return text.upper() if text.isalpha() else text


def build(spec: str, params: list[str] | None = None) -> tuple[Strategy, list[str]]:
    """``tsmom`` / ``dual_momentum`` (with ``NAME=VALUE`` params), ``hold:SPY``,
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
        if name in ("symbols", "risk") and isinstance(value, str):
            value = (value,)
        if name in ("symbols", "risk"):
            out.extend(value)
        elif name in ("defensive", "hurdle"):
            out.append(value)
    return list(dict.fromkeys(out))
