"""backtest.tickcheck: the data-quality report on recorded tick days catches what bends a judge."""

import csv
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from backtest import tickcheck
from backtest.ticks import QUOTE_FIELDS, TRADE_FIELDS

from app.core.market_calendar import NY

DAY = "2026-11-09"  # a Monday, a full trading day
OPEN = datetime.fromisoformat(f"{DAY}T09:30:00").replace(tzinfo=NY).timestamp()
CLOSE = OPEN + 6.5 * 3600


def _write(root: Path, quotes, trades, sym="SPY"):
    d = root / DAY
    d.mkdir(parents=True, exist_ok=True)
    for kind, fields, rows in (("quotes", QUOTE_FIELDS, quotes), ("trades", TRADE_FIELDS, trades)):
        with open(d / f"{sym}_{kind}.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(fields)
            w.writerows(rows)


def _clean(step=1.0, end=CLOSE):
    quotes, trades = [], []
    t, i = OPEN, 0
    while t <= end:
        bid = round(600 + (i % 7) * 0.01, 2)
        quotes.append([round(t, 3), bid, round(bid + 0.01, 2), 300, 400])
        if i % 3 == 0:
            trades.append([round(t + 0.5, 3), bid, 100, "ARCA", "", 0, 0])
        t, i = t + step, i + 1
    return quotes, trades


def _levels(root):
    return {name: lvl for lvl, name, _ in tickcheck.check(DAY, "SPY", str(root))["checks"]}


def test_a_clean_day_passes_with_its_spread_reported(tmp_path):
    _write(tmp_path, *_clean())
    res = tickcheck.check(DAY, "SPY", str(tmp_path))
    assert all(lvl == "OK" for lvl, _, _ in res["checks"]), res["checks"]
    assert res["stats"]["spread_median_ticks"] == 1 and res["stats"]["spread_one_tick"] == 1.0
    text, ok = tickcheck.report([DAY], str(tmp_path))
    assert ok and text.startswith(f"{DAY} SPY: OK")


def test_a_quote_stamped_before_the_one_ahead_of_it_fails(tmp_path):
    q, t = _clean()
    q[100][0], q[101][0] = q[101][0], q[100][0]  # binary searches on time would go wrong
    _write(tmp_path, q, t)
    assert _levels(tmp_path)["order"] == "FAIL"


def test_a_recorder_that_died_at_noon_fails_coverage(tmp_path):
    _write(tmp_path, *_clean(end=OPEN + 2.5 * 3600))
    lv = _levels(tmp_path)
    assert lv["coverage"] == "FAIL"


def test_a_long_silence_mid_session_fails_and_a_short_one_warns(tmp_path):
    q, t = _clean()
    gap = [r for r in q if not OPEN + 3600 < r[0] < OPEN + 3600 + 400]
    _write(tmp_path, gap, t)
    assert _levels(tmp_path)["gaps"] == "FAIL"
    short = [r for r in q if not OPEN + 3600 < r[0] < OPEN + 3600 + 90]
    _write(tmp_path, short, t)
    assert _levels(tmp_path)["gaps"] == "WARN"


def test_crossed_and_locked_quotes_are_counted(tmp_path):
    q, t = _clean()
    for r in q[::20]:  # 5%: the judges drop these, the day thins
        r[2] = r[1]
    _write(tmp_path, q, t)
    assert _levels(tmp_path)["crossed"] == "FAIL"


def test_prints_far_outside_the_quote_are_flagged_but_sub_penny_prints_are_not(tmp_path):
    q, t = _clean()
    for r in t[::10]:
        r[1] = r[1] + 1.00  # a dollar away: a bad print or a mismatched clock
    for r in t[1::10]:
        r[1] = r[1] + 0.005  # a midpoint execution: legitimate
    _write(tmp_path, q, t)
    res = tickcheck.check(DAY, "SPY", str(tmp_path))
    lv = {name: lvl for lvl, name, _ in res["checks"]}
    assert lv["prints"] == "FAIL" and lv["grid"] == "OK"
    assert res["stats"]["subpenny_prints"] > 0


def test_a_missing_day_fails_and_the_command_exits_1(tmp_path):
    (tmp_path / DAY).mkdir()
    (tmp_path / DAY / "SPY_quotes.csv").write_text(",".join(QUOTE_FIELDS) + "\n")
    assert _levels(tmp_path)["files"] == "FAIL"
    backend = Path(__file__).resolve().parents[1]
    r = subprocess.run(
        [sys.executable, "-m", "backtest", "tickcheck", "--dir", str(tmp_path), DAY],
        cwd=backend,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 1 and "[FAIL] files" in r.stdout, r.stdout + r.stderr


def test_pre_market_one_sided_quotes_and_form_t_prints_are_context_not_failures(tmp_path):
    """The real 11-30 pre-market: the stream's first row has an ask of 0, and about half the
    reported prints are FINRA Form T reports away from the lit quote. The judges read the
    regular session only, so neither fails the day; both are counted."""
    q, t = _clean()
    pre = OPEN - 5.5 * 3600  # 04:00
    early_q = [[pre, 600.0, 0.0, 1000, 0]] + [
        [pre + i, 600.0, 600.05, 300, 400] for i in range(1, 60)
    ]
    early_t = [[pre + i + 0.5, 601.0, 50, "FINRA", "T", 0, 0] for i in range(1, 50, 2)]
    _write(tmp_path, early_q + q, early_t + t)
    res = tickcheck.check(DAY, "SPY", str(tmp_path))
    assert all(lvl == "OK" for lvl, _, _ in res["checks"]), res["checks"]
    # 25 Form T prints a dollar away, and the clean day's print just after the close
    assert res["stats"]["ext_bad_quotes"] == 1 and res["stats"]["ext_far_prints"] == round(
        25 / 26, 3
    )


def test_a_one_sided_quote_in_the_regular_session_fails(tmp_path):
    """A bid of 0 passes the judges' ask > bid filter and halves the mid: a recorder restart
    mid-session can write one, so the day must not reach a judge unchecked."""
    q, t = _clean()
    q[500][1], q[500][3] = 0.0, 0
    _write(tmp_path, q, t)
    assert _levels(tmp_path)["values"] == "FAIL"


def test_the_longest_extended_hours_silence_is_reported_across_quotes_and_prints(tmp_path):
    """What the Tick Recorder's staleness alert sees: a stretch with neither a quote nor a print.
    A quote pause covered by prints isn't one, and the step across the regular session isn't."""
    q, t = _clean()
    t = [r for r in t if r[0] <= CLOSE]  # the clean day's print just after the close
    pre = OPEN - 3600  # 08:30
    post = CLOSE + 3600  # 17:00
    early_q = [[pre + i * 5, 600.0, 600.05, 300, 400] for i in range(10)]  # 08:30:00-08:30:45
    late_q = [[post, 600.0, 600.05, 300, 400], [post + 100, 600.0, 600.05, 300, 400]]
    late_t = [[post + 40, 600.02, 10, "FINRA", "T", 1, 0]]  # a print splits the 100 s pause
    late_q.append([post + 400, 600.0, 600.05, 300, 400])  # 300 s with nothing at all
    _write(tmp_path, early_q + q + late_q, t + late_t)
    res = tickcheck.check(DAY, "SPY", str(tmp_path))
    assert res["stats"]["ext_max_silence_s"] == 300.0
    assert res["stats"]["ext_max_silence_at"] == "17:01:40"
    assert all(lvl == "OK" for lvl, _, _ in res["checks"]), res["checks"]
