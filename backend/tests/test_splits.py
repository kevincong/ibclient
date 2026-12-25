"""``python -m backtest splits``: later splits found in the volumes IB divided."""

import json
import random
import sys
from datetime import date, timedelta

import backtest.__main__ as cli
import pytest
from backtest import splits
from backtest.data import DataStore

DAYS = [str(date(2025, 1, 1) + timedelta(days=i)) for i in range(400)]


def volumes(*eras, seed=1):
    """((days, factor), ...) oldest first: real volumes as IB shows them, divided and cut to six decimals."""
    rng = random.Random(seed)
    return [round(rng.randint(20_000, 3_000_000) / f, 6) for n, f in eras for _ in range(n)]


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize(
    "eras",
    [
        [(300, 1)],
        [(200, 10), (200, 1)],  # a 1-for-10
        [(200, 0.1), (200, 1)],  # a 10-for-1
        [(150, 200), (60, 10), (190, 1)],  # SOXS in 2026: 1-for-20, then 1-for-10
        [(395, 50), (5, 1)],  # a week ago
        [(20, 35), (380, 1)],
        [(400, 25)],  # the data ends before the split
        [(200, 0.05), (200, 1)],
        [(200, 7000), (200, 1)],
    ],
)
def test_every_day_gets_its_factor(eras, seed):
    want = [f for n, f in eras for _ in range(n)]
    got = splits.factors(volumes(*eras, seed=seed))
    wrong = [i for i, (a, b) in enumerate(zip(got, want, strict=True)) if a != b]
    assert len(wrong) <= 3, wrong  # a day or two around a split can fit both sides


def test_what_cannot_be_known_is_not_guessed():
    odd = [round(v / 0.797, 6) for v in volumes((200, 1))]  # a spin-off's adjustment
    got = splits.factors(odd + volumes((200, 1), seed=2))
    assert set(got[:195]) == {None} and set(got[205:]) == {1.0}
    assert splits.factor(volumes((5, 10))) is None  # too few days
    assert splits.factor([100.0 * n for n in range(3, 30)]) == 1  # round lots are no 50-for-1
    assert splits.factors([]) == [] and set(
        splits.factors([0.0] * 30 + volumes((30, 10), (30, 1)))[:55]
    ) == {10.0}


def bars(path, symbol, rows, kind="1day"):
    store = DataStore(str(path))
    store.save(
        symbol,
        [dict(date=d, open=c, high=c, low=c, close=c, volume=v) for d, c, v in rows],
        kind=kind,
    )
    return DataStore(str(path))


@pytest.fixture
def folder(tmp_path):
    """NOW never split; REV did 1-for-20 on 2025-07-20; END's data stops before its 1-for-8."""
    k = DAYS.index("2025-07-20")
    v = volumes((400, 1))
    bars(tmp_path, "NOW", zip(DAYS, [50.0] * 400, v, strict=True))
    bars(tmp_path, "REV", zip(DAYS, [40.0] * 400, volumes((k, 20), (400 - k, 1)), strict=True))
    bars(tmp_path, "END", zip(DAYS, [16.0] * 400, volumes((400, 8)), strict=True))
    return tmp_path


def test_splits_with_their_days_and_directions(folder):
    store = DataStore(str(folder))
    assert splits.find(store, "NOW").splits == [] and splits.find(store, "NONE") is None
    rev, end = splits.find(store, "REV"), splits.find(store, "END")
    assert (
        rev.splits == [("2025-07-20", 0.05)] and rev.later == 1
    )  # inside the data: its prices end on the real scale
    assert end.splits == [("2026-02-05", 0.125)] and end.later == 0.125 and end.last == DAYS[-1]
    assert [splits.words(r) for r in (0.05, 0.125, 10.0, 1.5)] == [
        "1-for-20",
        "1-for-8",
        "10-for-1",
        "1.5-for-1",
    ]


def test_the_command_writes_what_splits_json_lacks_and_real_prices_come_out(
    folder, monkeypatch, capsys
):
    def run(*args):
        monkeypatch.setattr(sys, "argv", ["backtest", "splits", "--data", str(folder), *args])
        cli.main()
        return capsys.readouterr().out

    assert DataStore(str(folder)).bars("END", "1day")[-1].close == 16.0
    out = run()
    assert (
        "REV    1-for-20 on 2025-07-20" in out
        and "3 symbols, 2 adjusted for a split, 0 partly unclear" in out
    )
    assert (
        "END    1-for-8 after 2026-02-04: its close there was 2.00, the file says 16; not in splits.json"
        in out
    )
    assert not (folder / "splits.json").exists()  # only with --write
    (folder / "splits.json").write_text(json.dumps({"OTHER": [["2025-01-01", 2]]}))
    assert "added to" in run("--write", "--symbols", "end,now")
    assert json.loads((folder / "splits.json").read_text()) == {
        "OTHER": [["2025-01-01", 2]],
        "END": [["2026-02-05", 0.125]],
    }
    assert DataStore(str(folder)).bars("END", "1day")[-1].close == 2.0
    assert "splits.json has it" in run("--write", "--symbols", "END")
    (folder / "splits.json").write_text(json.dumps({"END": [["2026-02-05", 0.5]]}))
    assert "BUT splits.json says 1-for-2: check its rows" in run("--write", "--symbols", "END")
    assert json.loads((folder / "splits.json").read_text()) == {
        "END": [["2026-02-05", 0.5]]
    }  # never overwritten


def test_minute_bars_alone_will_do_and_set_the_scale(tmp_path):
    """1-minute bars end 2025-03-31, before the split of 2025-07-20 the daily bars know."""
    k = DAYS.index("2025-07-20")
    daily = list(zip(DAYS, [40.0] * 400, volumes((k, 20), (400 - k, 1)), strict=True))
    minutes = [
        (f"{d} 09:3{m}:00-05:00", c, round(v / 2, 6)) for d, c, v in daily[:90] for m in (0, 1)
    ]  # fmt: skip
    store = bars(tmp_path / "m", "REV", minutes, "1min")
    assert splits.find(store, "REV").later in (
        0.05,
        0.025,
    )  # halves of a volume can need twice the factor
    bars(tmp_path / "both", "REV", daily)
    both = splits.find(bars(tmp_path / "both", "REV", minutes, "1min"), "REV")
    assert (
        both.last == "2025-03-31" and both.splits == [("2025-07-20", 0.05)] and both.later == 0.05
    )
