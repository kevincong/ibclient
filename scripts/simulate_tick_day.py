#!/usr/bin/env python3
"""Simulate one trading day of tick recording end to end and check every step.

Usage: scripts/simulate_tick_day.py [--scale 1.0] [--keep] [--s3 --admin-profile P]

What it does, in a temp sandbox (nothing touches the real data, and the sandbox is deleted at the end
unless --keep): generates SPY and QQQ ticks over 04:00-20:00 New York (scale 1.0 = 2.7M quotes and 0.83M
trades), pushes them through the real TickRecorder (a fake stream stands in for the backend), checks the
closed-day rule (a just-written day waits, an idle day converts, the next day's files stay open), that
ticks.read of the Parquet equals the CSV rows exactly, and that the day shrank. With --s3 it also runs the
real sync with the upload profile from .env (fake 2019 dates, a few small test objects under the real
prefixes), checks the bucket with verify_backup, downloads the Parquet with the admin profile and compares
it byte for byte, runs the sync again (archives must not upload twice), and finally DELETES every test
object (all versions) with the admin profile, refusing anything that is not one of its own keys.
Exit status 1 if any check fails. Output is masked (no bucket, account or home path).
"""

import argparse
import asyncio
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
sys.path.insert(0, os.path.join(ROOT, "backend", "algo"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from backtest import datasets, offsite  # noqa: E402
from backtest.recordings import ticks  # noqa: E402
from backtest.redact import mask  # noqa: E402

from app.core.market_calendar import NY  # noqa: E402
from tools import tick_recorder as rec  # noqa: E402

DAY = date(2019, 3, 4)  # a Monday long ago: never collides with real data or real keys
NEXT = DAY + timedelta(days=1)
OWN_KEYS = re.compile(
    r"^(recordings/data/ticks/2019-03-0[45]/|recordings/data/scans/2019-03-04/"
    r"|sensitive/data/executions/2019-03-04\.json$|sensitive/memory/_selftest\.md$"
    r"|market/dm_selftest\.tar\.gz$|derived/zz_selftest\.tar\.gz$)"
)
failures: list[str] = []


def say(text: str = "") -> None:
    print(mask(text))


def check(ok: bool, what: str) -> None:
    say(f"   [{'OK' if ok else 'FAIL'}] {what}")
    if not ok:
        failures.append(what)


def ts(d: date, h: int, m: int = 0, s: float = 0.0) -> float:
    return datetime(d.year, d.month, d.day, h, m, tzinfo=NY).timestamp() + s


def day_ticks(rng: random.Random, n_quotes: int, n_trades: int, base: float):
    """Rows in the backend's stream format, time ordered, 04:00-20:00 NY, 90% inside RTH, one-cent
    steps, sizes in lots, a few fractional trade sizes and unreported prints."""
    rth0, rth1, t0, t1 = ts(DAY, 9, 30), ts(DAY, 16), ts(DAY, 4), ts(DAY, 20)
    n = n_quotes + n_trades
    stamps = sorted(
        rng.uniform(rth0, rth1) if rng.random() < 0.9 else rng.uniform(t0, t1) for _ in range(n)
    )
    kinds = ["q"] * n_quotes + ["t"] * n_trades
    rng.shuffle(kinds)
    mid, rows = base, []
    exch, conds = ["NSDQ", "ARCA", "NYSE", "IEX", "BATS", "EDGX"], ["", "", "", "12", "12 37", "T"]
    for i, (t, k) in enumerate(zip(stamps, kinds, strict=True), 1):
        t = round(t, 3)
        mid = round(max(1.0, mid + rng.choice((-0.01, 0, 0, 0.01))), 2)
        bid = round(mid - 0.01 * rng.choice((0, 0, 1)), 2)
        ask = round(bid + 0.01 * rng.choice((1, 1, 1, 2)), 2)
        if k == "q":
            rows.append((i, "q", t, bid, ask, 100 * rng.randint(1, 40), 100 * rng.randint(1, 40)))
        else:
            px = rng.choice((bid, ask, round((bid + ask) / 2, 3)))
            size = rng.choice((1, 10, 50, 100, 100, 200, 500, 1000, 2500)) + (
                0.5 if rng.random() < 0.002 else 0
            )
            rows.append(
                (
                    i,
                    "t",
                    t,
                    px,
                    size,
                    rng.choice(exch),
                    rng.choice(conds),
                    int(rng.random() < 0.03),
                    0,
                )
            )
    return rows


class FakeBackend:
    """Serves the stream the way /market/ticks does: rows after `since`, at most 20,000."""

    def __init__(self, streams):
        self.streams = streams

    async def ticks(self, symbol, since):
        out = self.streams[symbol][since : since + 20_000]  # seq == index + 1
        return {"symbol": symbol, "seq": since + len(out), "dropped": 0, "ticks": out}

    async def aclose(self):
        pass


async def record(streams, folder):
    algo = rec.TickRecorder()
    algo.dir = folder
    algo.backend = FakeBackend(streams)
    rec.SYMBOLS[:] = list(streams)
    algo.seq = dict.fromkeys(streams, 0)
    while any(algo.seq[s] < len(streams[s]) for s in streams):
        await algo.poll()
    return algo


def put(path: str, text: str) -> None:
    with open(path, "w") as f:
        f.write(text)


def du(path):
    return sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(path) for f in fs)


def md5(path):
    with open(path, "rb") as f:
        return hashlib.md5(f.read()).hexdigest()


def aws(profile, region, *args):
    cmd = ["aws", "--profile", profile, "--region", region, *args]
    return subprocess.run(cmd, capture_output=True, text=True)


def local_part(sandbox: str, scale: float) -> dict:
    rng = random.Random(11)
    n = lambda x: max(50, int(x * scale))  # noqa: E731
    streams = {
        "SPY": day_ticks(rng, n(1_500_000), n(450_000), 520.0),
        "QQQ": day_ticks(rng, n(1_200_000), n(380_000), 440.0),
    }
    for s, base in (
        ("SPY", 520.0),
        ("QQQ", 440.0),
    ):  # two ticks after midnight: the next day's files
        k = len(streams[s])
        streams[s] += [
            (k + 1, "q", ts(NEXT, 0, 0, 3.1), base, base + 0.01, 100, 200),
            (k + 2, "t", ts(NEXT, 0, 0, 4.2), base, 100, "NSDQ", "", 0, 0),
        ]
    root = os.path.join(sandbox, "backtest", "data", "ticks")
    say(
        "== 1. record a day through the real TickRecorder (a fake stream stands in for the backend)"
    )
    t = time.time()
    algo = asyncio.run(record(streams, root))
    say(f"   {algo.quotes:,} quotes and {algo.trades:,} trades written in {time.time() - t:.0f}s")
    day_dir, next_dir = os.path.join(root, str(DAY)), os.path.join(root, str(NEXT))
    check(
        sorted(os.listdir(day_dir))
        == ["QQQ_quotes.csv", "QQQ_trades.csv", "SPY_quotes.csv", "SPY_trades.csv"],
        "four CSVs for the day",
    )
    check(os.path.isdir(next_dir), "ticks after midnight went to the next day's folder")
    truth = {(s, k): ticks.read(DAY, s, k, root) for s in streams for k in ("quotes", "trades")}
    csv_bytes = du(day_dir)

    say("== 2. the closed-day rule")
    check(ticks.compress(root) == 0, "nothing converts while the files were just written")
    old = time.time() - 3600
    for f in os.scandir(day_dir):
        os.utime(f.path, (old, old))
    converted = ticks.compress(root)
    check(converted == 4, f"an hour later the day's 4 files convert ({converted})")
    check(
        all(f.endswith(".csv") for f in os.listdir(next_dir)),
        "the next day's files stay CSV (still open)",
    )
    names = sorted(os.listdir(day_dir))
    check(
        names
        == ["QQQ_quotes.parquet", "QQQ_trades.parquet", "SPY_quotes.parquet", "SPY_trades.parquet"],
        f"all four became Parquet ({names})",
    )
    check(
        du(day_dir) < csv_bytes * 0.3,
        f"the day shrank: {csv_bytes / 1e6:.1f} MB -> {du(day_dir) / 1e6:.2f} MB",
    )
    for (s, k), want in truth.items():
        check(
            ticks.read(DAY, s, k, root) == want,
            f"ticks.read of {s} {k} equals the CSV rows exactly ({len(want):,} rows)",
        )
    return {"root": root, "day_dir": day_dir}


def s3_part(sandbox: str, admin: str) -> None:
    from verify_backup import verify

    cfg = offsite.settings()
    miss = [k for k in offsite.KEYS if not cfg.get(k)]
    if miss:
        say(f"== S3 skipped: {', '.join(miss)} not set in .env")
        return
    bucket, region = cfg["TICK_S3_BUCKET"], cfg["AWS_REGION"]
    B = sandbox
    say("== 3. the S3 sync (upload profile, fake 2019 dates, real prefixes)")
    for d in (
        "backtest/data/executions",
        "backtest/data/dm_selftest",
        "backtest/results/zz_selftest",
        "backtest/data/scans",
        "memory",
    ):
        os.makedirs(os.path.join(B, d), exist_ok=True)
    put(os.path.join(B, "backtest/data/executions", f"{DAY}.json"), json.dumps([{"fill": 1}]))
    for i in range(3):
        put(
            os.path.join(B, "backtest/data/dm_selftest", f"X{i}.csv"),
            "date,close\n" + "2019-01-02,100\n" * 300,
        )
        put(os.path.join(B, "backtest/results/zz_selftest", f"run{i}.log"), "line\n" * 500)
    for day in (str(DAY), str(date.today())):  # a finished day, and TODAY (which must not upload)
        os.makedirs(os.path.join(B, "backtest/data/scans", day), exist_ok=True)
        put(os.path.join(B, "backtest/data/scans", day, "HOT.csv"), "ts,rank,symbol\n1,1,AAA\n")
    put(os.path.join(B, "memory", "_selftest.md"), "# self test\n")
    state = os.path.join(sandbox, "s3_state.json")
    mem = os.path.join(B, "memory")
    ok, lines = offsite.run(date.today(), backend=B, cfg=cfg, memory=mem, state_file=state)
    check(ok, "the sync reports ok: " + "; ".join(line.split(":")[0] for line in lines[:6]))
    ok2, lines2 = offsite.run(date.today(), backend=B, cfg=cfg, memory=mem, state_file=state)
    check(
        ok2 and sum(line.startswith("unchanged") for line in lines2) == 2,
        "the second run uploads no archive again",
    )
    plan = datasets.backup_plan(B)
    plan.append((os.path.relpath(mem, B), "sensitive/memory"))
    _, problems = verify(plan, B, cfg, date.today())
    check(problems == 0, "verify_backup finds everything the sync promises in the bucket")
    leaked = aws(
        admin,
        region,
        "s3api",
        "list-objects-v2",
        "--bucket",
        bucket,
        "--prefix",
        f"recordings/data/scans/{date.today()}/",
    )
    listing = json.loads(leaked.stdout) if leaked.stdout.strip() else {}
    check(leaked.returncode == 0 and not listing.get("Contents"), "today's folder was not uploaded")
    check(
        "2019-03-05"
        not in aws(
            admin, region, "s3", "ls", f"s3://{bucket}/recordings/data/ticks/", "--recursive"
        ).stdout,
        "the open day was not uploaded",
    )
    dl = os.path.join(sandbox, "dl")
    os.makedirs(dl)
    aws(
        admin,
        region,
        "s3",
        "cp",
        f"s3://{bucket}/recordings/data/ticks/{DAY}/",
        dl,
        "--recursive",
        "--only-show-errors",
    )
    same = (
        all(
            md5(os.path.join(dl, n)) == md5(os.path.join(B, "backtest/data/ticks", str(DAY), n))
            for n in os.listdir(dl)
        )
        and len(os.listdir(dl)) == 4
    )
    check(same, "the four Parquet files downloaded from S3 are byte-identical to the local ones")

    say("== 4. delete every test object (all versions) with the admin profile")
    objs = []
    for p in (
        "recordings/data/ticks/2019-03-0",
        "recordings/data/scans/2019-03-04/",
        f"sensitive/data/executions/{DAY}.json",
        "sensitive/memory/_selftest.md",
        "market/dm_selftest.tar.gz",
        "derived/zz_selftest.tar.gz",
    ):
        r = aws(
            admin,
            region,
            "s3api",
            "list-object-versions",
            "--bucket",
            bucket,
            "--prefix",
            p,
            "--output",
            "json",
        )
        data = json.loads(r.stdout) if r.stdout.strip() else {}
        objs += [
            {"Key": o["Key"], "VersionId": o["VersionId"]}
            for k in ("Versions", "DeleteMarkers")
            for o in data.get(k, [])
        ]
    foreign = [o["Key"] for o in objs if not OWN_KEYS.match(o["Key"])]
    check(
        not foreign, f"every object to delete is one of this test's own keys ({len(objs)} versions)"
    )
    if not foreign:
        for i in range(0, len(objs), 500):
            r = aws(
                admin,
                region,
                "s3api",
                "delete-objects",
                "--bucket",
                bucket,
                "--delete",
                json.dumps({"Objects": objs[i : i + 500], "Quiet": True}),
            )
            check(r.returncode == 0, "deleted a batch of test object versions")
    left = aws(
        admin,
        region,
        "s3api",
        "list-object-versions",
        "--bucket",
        bucket,
        "--prefix",
        "recordings/data/ticks/2019-",
        "--query",
        "length(Versions||`[]`)",
        "--output",
        "text",
    )
    check(left.stdout.strip() in ("0", "None", ""), "nothing of the test is left in the bucket")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "--scale",
        type=float,
        default=1.0,
        help="1.0 = 2.7M quotes + 0.83M trades; the tests use 0.005",
    )
    ap.add_argument("--keep", action="store_true", help="keep the sandbox folder")
    ap.add_argument(
        "--s3",
        action="store_true",
        help="also run the real sync (needs .env settings and --admin-profile)",
    )
    ap.add_argument(
        "--admin-profile",
        help="AWS admin profile: downloads the test files and deletes the test objects",
    )
    args = ap.parse_args()
    if args.s3 and not args.admin_profile:
        print("--s3 needs --admin-profile (to read the files back and delete the test objects)")
        return 2
    sandbox = tempfile.mkdtemp(prefix="ibclient-sim-")
    try:
        local_part(sandbox, args.scale)
        if args.s3:
            s3_part(sandbox, args.admin_profile)
    finally:
        if args.keep:
            say(f"sandbox kept: {sandbox}")
        else:
            shutil.rmtree(sandbox, ignore_errors=True)
            say("sandbox deleted")
    say(f"\n{len(failures)} check(s) failed" if failures else "\nall checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
