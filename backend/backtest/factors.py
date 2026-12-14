"""Fama-French factor regression of a daily strategy's returns (``daily --factors``).

How much of a daily strategy's return is just exposure to known factors? Regress its daily
excess return (return - the risk-free rate) on the Fama-French five factors plus momentum
(Kenneth R. French Data Library, ``backtest/data/ff_factors``):

    r - rf = alpha + b_mkt MKT-RF + b_smb SMB + b_hml HML + b_rmw RMW + b_cma CMA + b_mom MOM + e

``alpha`` is what's left after the factor exposures, annualised (x 252); its t uses Newey-West
standard errors (5 lags: daily returns of a strategy holding for weeks are autocorrelated, which
makes the plain OLS t too large). Only days the factor file covers are used: the library is
updated monthly, so the last weeks of a backtest usually have no factors (``coverage`` says so).

Plain Python (7 regressors, a few thousand days): no numpy at runtime.
"""

import math
from datetime import date

from backtest import columnar

FACTOR_FILE = "backtest/data/ff_factors/factors_daily.csv"
FACTORS = ("mkt_rf", "smb", "hml", "rmw", "cma", "mom")
NW_LAGS = 5
TRADING_DAYS = 252


def load(path: str = FACTOR_FILE) -> dict[date, dict[str, float]]:
    """Date -> factor returns and rf as fractions (the file holds percent per day)."""
    out = {}
    for row in columnar.dict_rows(path):
        out[date.fromisoformat(row["date"])] = {k: float(row[k]) / 100 for k in (*FACTORS, "rf")}
    return out


def _solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    """a x = b by Gauss-Jordan with partial pivoting; None if singular."""
    n = len(b)
    m = [[*row, b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-18:
            return None
        m[col], m[piv] = m[piv], m[col]
        p = m[col][col]
        m[col] = [v / p for v in m[col]]
        for r in range(n):
            if r != col and m[r][col]:
                f = m[r][col]
                m[r] = [v - f * w for v, w in zip(m[r], m[col], strict=True)]
    return [m[i][n] for i in range(n)]


def _inverse(a: list[list[float]]) -> list[list[float]] | None:
    n = len(a)
    cols = []
    for j in range(n):
        col = _solve(a, [1.0 if i == j else 0.0 for i in range(n)])
        if col is None:
            return None
        cols.append(col)
    return [[cols[j][i] for j in range(n)] for i in range(n)]


def regress(
    dates: list[date],
    returns: list[float],
    table: dict[date, dict[str, float]],
    start: date | None = None,
    end: date | None = None,
    lags: int = NW_LAGS,
) -> dict:
    """OLS of excess returns on the factors over the days in [start, end] that the table covers.
    Returns n, coverage (days used / days in the period), last factor day, alpha (daily and per
    year), its Newey-West t, each factor's beta and t, and R^2; ``{"n": k}`` when too few days."""
    names = ("alpha", *FACTORS)
    period = [
        (d, r)
        for d, r in zip(dates, returns, strict=True)
        if (start is None or d >= start) and (end is None or d <= end)
    ]
    rows = [
        (r - table[d]["rf"], [1.0, *(table[d][f] for f in FACTORS)])
        for d, r in period
        if d in table
    ]
    n, k = len(rows), len(names)
    used = [d for d, _ in period if d in table]
    base = {
        "n": n,
        "coverage": n / len(period) if period else 0.0,
        "last_factor_day": max(table).isoformat() if table else None,
        "first_day": used[0].isoformat() if used else None,
        "last_day": used[-1].isoformat() if used else None,
    }
    if n <= k + lags:
        return base
    xtx = [[sum(x[i] * x[j] for _, x in rows) for j in range(k)] for i in range(k)]
    xty = [sum(x[i] * y for y, x in rows) for i in range(k)]
    inv = _inverse(xtx)
    beta = _solve(xtx, xty)
    if inv is None or beta is None:
        return base
    resid = [y - sum(b * v for b, v in zip(beta, x, strict=True)) for y, x in rows]
    # Newey-West: S = sum_t e_t^2 x_t x_t' + sum_l w_l sum_t e_t e_{t-l} (x_t x_{t-l}' + x_{t-l} x_t')
    s = [[0.0] * k for _ in range(k)]
    for t, (_, x) in enumerate(rows):
        e2 = resid[t] ** 2
        for i in range(k):
            for j in range(k):
                s[i][j] += e2 * x[i] * x[j]
    for lag in range(1, lags + 1):
        w = 1 - lag / (lags + 1)
        for t in range(lag, n):
            ee = w * resid[t] * resid[t - lag]
            xt, xl = rows[t][1], rows[t - lag][1]
            for i in range(k):
                for j in range(k):
                    s[i][j] += ee * (xt[i] * xl[j] + xl[i] * xt[j])
    cov = [
        [sum(inv[i][a] * s[a][b] * inv[b][j] for a in range(k) for b in range(k)) for j in range(k)]
        for i in range(k)
    ]
    ys = [y for y, _ in rows]
    mean_y = sum(ys) / n
    ss_tot = sum((y - mean_y) ** 2 for y in ys)
    ss_res = sum(e * e for e in resid)
    out = dict(base)
    for i, name in enumerate(names):
        se = math.sqrt(cov[i][i]) if cov[i][i] > 0 else float("nan")
        out[name] = beta[i]
        out[f"t_{name}"] = beta[i] / se if se and not math.isnan(se) else float("nan")
    out["alpha_per_year"] = beta[0] * TRADING_DAYS
    out["r2"] = 1 - ss_res / ss_tot if ss_tot > 0 else float("nan")
    return out


def describe(spec: str, res: dict) -> str:
    """One line per strategy: alpha / year (t), betas (t), R^2, days used."""
    if "alpha" not in res:
        return f"  {spec[:28]:28s} too few days with factors ({res['n']}; factors end {res['last_factor_day']})"
    betas = " ".join(f"{f} {res[f]:+.2f}({res['t_' + f]:+.1f})" for f in FACTORS)
    return (
        f"  {spec[:28]:28s} alpha/y {res['alpha_per_year']:+.1%} (t {res['t_alpha']:+.2f}) | {betas} | "
        f"R2 {res['r2']:.2f} | {res['n']} days ({res['coverage']:.0%} of the period)"
    )
