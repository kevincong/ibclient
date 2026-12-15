#!/usr/bin/env python3
"""The t a PASS must reach, given how many variants its dataset has already seen.

Every variant tried on a dataset is another chance for noise to look like an edge: the best of 20
independent null variants clears t 2 about one time in three (1 - 0.977^20 = 0.37). So a judge's
bar rises with the dataset's
variant count, from the registry's "Variants tried per dataset" table (its `Count` column; a
local registry's table, when it exists, adds its own variants to a dataset of the same name):

    t_bar(N) = max(2.0, the one-sided 1 - 0.05 / N quantile)     Bonferroni over the N variants

of Student's t with the test's degrees of freedom (``df`` = its independent units - 1: days for a
t on daily means, clusters for a clustered t), or of the normal when ``df`` is None (many units).
2.0 is the floor every judge here already used. N counts the test's own variants too.

Correlated variants are fewer chances: 20 neighbouring parameter values that rise and fall together
are closer to a few independent tries than to 20. ``effective_variants`` measures that from the
variants' results on the same units (one column per variant, one row per day; Li & Ji 2005: the
eigenvalues of their correlation matrix, each counting 1 if >= 1 plus its fractional part), and a
judge may count its own variants that way: ``bar(dataset, own=effective, ...)`` and
``evidence(..., raw=<variants tried>)``, which adds `, own <E> effective of <R>` to the text. With
fewer than MIN_ROWS rows the correlations are too noisy to trust and the raw count stands. A
dataset's `Count` may likewise be raised by a test's effective variants (the text column keeps the
raw number). Few rows make independent variants look correlated by chance, which would read as
fewer variants: the estimate is scaled up by raw / what independent noise of the same shape gives.

Usage:
    python research/judges/multiplicity.py                      # every dataset: count and bar
    python research/judges/multiplicity.py "DATASET" [OWN] [DF] # the bar a new (unregistered) test will need,
                                                                # and the Evidence text a PASS row needs
    python research/judges/multiplicity.py effective RESULTS.csv  # raw and effective variants of a
                                                                # CSV: a column per variant, a row per day
In a judge:  from multiplicity import bar, evidence   (research/judges on sys.path; the test's own
variants are already in the table then, counted once). In a draft: bar_new (the table plus OWN).
A PASS row's Evidence must contain `t <t> >= bar <bar> (<N> variants on <dataset>)`, as
`evidence()` writes it; research/check_registry.py checks the arithmetic and the dataset.
"""

import math
import os
import re
import sys
from statistics import NormalDist

HERE = os.path.dirname(os.path.abspath(__file__))
REGISTRY = os.path.join(os.path.dirname(HERE), "REGISTRY.md")
PRIVATE = os.path.join(os.path.dirname(HERE), "private", "REGISTRY.md")
ALPHA = 0.05
FLOOR = 2.0
TABLE = ("<!-- variants:start -->", "<!-- variants:end -->")
COLUMNS = ["Dataset", "Variants so far", "Count"]
MIN_ROWS = 10  # fewer units than this: the raw variant count stands
NULL_DRAWS = 21  # independent-noise draws for the small-sample correction
PASS_HEAD = re.compile(r"t (-?\d+(?:\.\d+)?) >= bar (\d+(?:\.\d+)?) \((\d+) variants on ")
PASS_TAIL = re.compile(r"(?:, df (\d+))?(?:, own (\d+) effective of (\d+))?\)")
# A change to an algo that already runs passes when it nets more than the shipped configuration on the
# same data and costs (owner's rule, 2026-12-11: "fail only means it's worse than current, pass means
# it's better than current"): its Evidence states the margin. The t and its bar go beside, not decisive.
RELATIVE = re.compile(r"better than current: \$?([+-]?\d+(?:\.\d+)?)")


def effective_variants(results) -> int:
    """Independent tries among the variants whose results are the columns of ``results`` (rows =
    the same days or units for every variant; a row with a missing value is dropped). A column that
    never changes counts 1 on its own. Never above the raw count, never under 1."""
    import numpy as np

    x = np.asarray(results, dtype=float)
    if x.ndim != 2 or x.shape[1] == 0:
        raise ValueError("results: a row per unit, a column per variant")
    raw = x.shape[1]
    x = x[~np.isnan(x).any(axis=1)]
    if len(x) < MIN_ROWS:
        return raw
    moving = x.std(axis=0) > 0
    flat = int(raw - moving.sum())
    if moving.sum() <= 1:
        return max(1, min(raw, flat + int(moving.sum())))
    k = int(moving.sum())
    m = _li_ji(np.corrcoef(x[:, moving], rowvar=False))
    # Few rows make independent columns look correlated (a large eigenvalue by chance), which reads
    # as fewer variants: scale by what independent noise of the same shape gives (fixed seed)
    rng = np.random.default_rng(0)
    null = [_li_ji(np.corrcoef(rng.standard_normal((len(x), k)), rowvar=False)) for _ in range(NULL_DRAWS)]
    m *= k / min(k, float(np.median(null)))
    return max(1, min(raw, math.ceil(m - 1e-6) + flat))


def _li_ji(corr) -> float:
    """Li & Ji's effective number of tests of a correlation matrix."""
    import numpy as np

    eig = np.round(np.abs(np.linalg.eigvalsh(corr)), 6)
    return float(np.sum((eig >= 1) + (eig - np.floor(eig))))


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction of the incomplete beta function (modified Lentz)."""
    tiny, qab, qap, qam = 1e-300, a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    return h


def _ibeta(a: float, b: float, x: float) -> float:
    """The regularized incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1 - x)
    if x < (a + 1.0) / (a + b + 2.0):
        return math.exp(ln) * _betacf(a, b, x) / a
    return 1.0 - math.exp(ln) * _betacf(b, a, 1.0 - x) / b


def t_cdf(t: float, df: int) -> float:
    """P(T <= t) for Student's t with ``df`` degrees of freedom."""
    tail = 0.5 * _ibeta(df / 2.0, 0.5, df / (df + t * t))
    return 1.0 - tail if t >= 0 else tail


def t_quantile(p: float, df: int | None) -> float:
    """The ``p`` quantile (p > 0.5) of Student's t, or of the normal when ``df`` is None."""
    z = NormalDist().inv_cdf(p)
    if df is None:
        return z
    lo, hi = z, max(2 * z, 1.0)
    while t_cdf(hi, df) < p:
        hi *= 2
    for _ in range(200):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if t_cdf(mid, df) < p else (lo, mid)
    return (lo + hi) / 2


def t_bar(variants: int, df: int | None = None, alpha: float = ALPHA) -> float:
    """The t a one-sided PASS needs after ``variants`` variants (Bonferroni), never under 2.0."""
    n = max(1, int(variants))
    return max(FLOOR, t_quantile(1.0 - alpha / n, df))


def table(path: str = REGISTRY) -> dict[str, int]:
    """Dataset -> Count from a registry's variants table ({} when the file or table is missing)."""
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        text = f.read()
    if TABLE[0] not in text:
        return {}
    body = text.split(TABLE[0], 1)[1].split(TABLE[1], 1)[0]
    out = {}
    for line in [x for x in body.splitlines() if x.startswith("|")][2:]:
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == len(COLUMNS) and cells[2].isdigit():
            out[cells[0]] = int(cells[2])
    return out


def table_problems(path: str) -> list[str]:
    """What is wrong with a registry's variants table (none when it has no table)."""
    with open(path) as f:
        text = f.read()
    if TABLE[0] not in text:
        return []
    if TABLE[1] not in text:
        return ["variants table: end marker missing"]
    body = text.split(TABLE[0], 1)[1].split(TABLE[1], 1)[0]
    lines = [x for x in body.splitlines() if x.startswith("|")]
    if not lines:
        return ["variants table: empty"]
    header = [c.strip() for c in lines[0].strip().strip("|").split("|")]
    if header != COLUMNS:
        return [f"variants table: header is {header}, expected {COLUMNS}"]
    problems, seen = [], set()
    for line in lines[2:]:
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != len(COLUMNS):
            problems.append(f"variants table: row with {len(cells)} columns: {line[:60]}")
            continue
        if not cells[2].isdigit():
            problems.append(f"variants table: {cells[0]}: Count {cells[2]!r} is not a whole number")
        if cells[0] in seen:
            problems.append(f"variants table: {cells[0]} listed twice")
        seen.add(cells[0])
    return problems


def counts(public: str = REGISTRY, private: str = PRIVATE) -> dict[str, int]:
    """Dataset -> variants so far, the public table plus a local registry's."""
    pub, priv = table(public), table(private)
    return {k: pub.get(k, 0) + priv.get(k, 0) for k in set(pub) | set(priv)}


def variants(dataset: str, public: str = REGISTRY, private: str = PRIVATE) -> int:
    """Variants spent on ``dataset`` so far: the public count plus a local registry's."""
    known = counts(public, private)
    if dataset not in known:
        raise KeyError(f"{dataset!r} is not in the variants table; known: {sorted(known)}")
    return known[dataset]


def bar(dataset: str, own: int = 1, df: int | None = None) -> tuple[int, float]:
    """(N, t bar) for a REGISTERED test on ``dataset`` (what a judge calls): N = the dataset's count,
    which already holds the test's own ``own`` variants, since a test is registered and its variants
    counted before its judge runs. Adding ``own`` again counted them twice (R68 12-14: N 4, bar 2.31,
    for a 2-variant test on a new dataset; 2.01 is right). A count under ``own`` means the test was
    never added to the table: refused, rather than a bar too low."""
    n = variants(dataset)
    if n < max(1, own):
        raise ValueError(
            f"{dataset!r} has {n} variants in the table, fewer than this test's own {own}: "
            "add the test's variants to the table before its judge runs"
        )
    return n, t_bar(n, df)


def bar_new(dataset: str | None, own: int = 1, df: int | None = None) -> tuple[int, float]:
    """(N, t bar) a test NOT yet in the table will need once registered (drafts): the dataset's
    count (0 for a new dataset, ``None``) plus ``own``."""
    n = (variants(dataset) if dataset is not None else 0) + max(1, own)
    return n, t_bar(n, df)


def evidence(
    t: float, dataset: str, own: int = 1, df: int | None = None, raw: int | None = None
) -> str:
    """The text a PASS row's Evidence carries (check_registry.py re-checks it). ``raw`` = the
    variants the test tried when ``own`` is their effective number (``effective_variants``)."""
    n, b = bar(dataset, own, df)
    return _evidence_text(t, n, b, dataset, own, df, raw)


def _evidence_text(t, n, b, dataset, own, df, raw) -> str:
    tail = f", df {df}" if df is not None else ""
    if raw is not None:
        tail += f", own {max(1, own)} effective of {raw}"
    return f"t {t:.2f} >= bar {b:.2f} ({n} variants on {dataset}{tail})"


def _dataset_and_tail(rest: str, counts: dict[str, int]):
    """(dataset, tail match) from the Evidence text after 'variants on ': a known dataset name
    (longest first: names may hold parentheses), else the text up to the tail as an unknown name."""
    for name in sorted(counts, key=len, reverse=True):
        if rest.startswith(name):
            tail = PASS_TAIL.match(rest, len(name))
            if tail:
                return name, tail
    m = re.match(r"([^,]+?\)?)" + PASS_TAIL.pattern, rest)  # an unknown name: to its last ')' before the tail
    return (m[1].strip(), PASS_TAIL.match(rest, m.end(1))) if m else None


def pass_problems(rid: str, evidence_text: str, counts: dict[str, int]) -> list[str]:
    """A PASS row's Evidence must show a t at or above the bar for the variants it names, or, for a
    change to a running algo, a positive margin over the shipped configuration (``RELATIVE``)."""
    rel = RELATIVE.search(evidence_text)
    if rel:
        if float(rel[1]) > 0:
            return []
        return [f"{rid}: 'better than current: {rel[1]}' is not better: a PASS needs a margin > 0"]
    head = PASS_HEAD.search(evidence_text)
    parsed = head and _dataset_and_tail(evidence_text[head.end() :], counts)
    if not head or not parsed:
        return [
            f"{rid}: a PASS needs 't <t> >= bar <bar> (<N> variants on <dataset>)' in Evidence "
            "(research/judges/multiplicity.py evidence())"
        ]
    t, stated, n = float(head[1]), float(head[2]), int(head[3])
    dataset, tail = parsed
    df, own, raw = tail[1], tail[2], tail[3]
    problems = []
    if own and not 1 <= int(own) <= int(raw):
        problems.append(f"{rid}: own {own} effective of {raw}: must be between 1 and the variants tried")
    if dataset not in counts:
        problems.append(f"{rid}: dataset {dataset!r} is not in the variants table")
    elif n < counts[dataset]:
        problems.append(
            f"{rid}: {n} variants named, but {dataset!r} has seen {counts[dataset]}: the bar counts "
            "them all (a dataset read again after a PASS gets a new name, so the PASS keeps its N)"
        )
    need = t_bar(n, int(df) if df else None)
    if abs(stated - need) > 0.01:
        problems.append(f"{rid}: bar {stated} for {n} variants should be {need:.2f}")
    if t < need:
        problems.append(f"{rid}: PASS with t {t} under the bar {need:.2f} for {n} variants")
    return problems


def main() -> int:
    if len(sys.argv) == 1:
        for name, n in sorted(counts().items()):
            print(f"{n:6d}  next bar t {t_bar(n + 1):.2f}  {name}")
        return 0
    if sys.argv[1] == "effective":
        import csv

        with open(sys.argv[2], newline="") as f:
            rows = list(csv.reader(f))
        values = [[float(c) if c.strip() else math.nan for c in r] for r in rows[1:]]
        e = effective_variants(values)
        print(f"{len(rows[0])} variants, {e} effective ({len(values)} rows)")
        return 0
    dataset = sys.argv[1]
    own = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    df = int(sys.argv[3]) if len(sys.argv) > 3 else None
    try:
        variants(dataset)
    except KeyError:
        known = None  # a new dataset: its row comes with the test's registration
    else:
        known = dataset
    n, b = bar_new(known, own, df)
    print(f"{dataset}: {n} variants with this test's {own} (once registered); a PASS needs t >= {b:.2f}")
    text = _evidence_text(b, n, b, dataset, own, df, None)
    print("Evidence:", text.replace(f"t {b:.2f}", "t <t>", 1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
