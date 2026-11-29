#!/usr/bin/env python3
"""Is the S3 backup complete? Read-only: lists the bucket, changes nothing.

Usage: scripts/verify_backup.py [--profile P] [--no-sensitive] [--max-age-days 3]
Exit status 1 when something a sync promises is missing from the bucket.

For every item of the backup plan (``python -m backtest data --plan``) it lists the objects under
the item's prefix and compares them with the files a sync would upload today (finished days only,
converted tick days, no dotfiles; see ``backtest/offsite.expected_objects``): files missing from
the bucket, files whose size differs (a growing journal is expected to lag), and for the archives
(``market/`` and ``derived/``) that the object exists and how old it is. Also warns when the newest
object of a prefix is older than ``--max-age-days`` while local files are newer. The upload-only
profile can list its prefixes, so it is enough; no read access is needed.
"""

import argparse
import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
from backtest.redact import mask  # noqa: E402


def list_prefix(cfg: dict, prefix: str, runner=subprocess.run) -> dict[str, tuple[int, str]]:
    """{key: (size, last modified ISO)} of every object under ``prefix``."""
    cmd = ["aws", "s3api", "list-objects-v2", "--bucket", cfg["TICK_S3_BUCKET"], "--prefix", prefix]
    cmd += ["--profile", cfg["AWS_PROFILE"], "--region", cfg["AWS_REGION"], "--output", "json"]
    r = runner(cmd, capture_output=True, text=True, timeout=300)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[-1][:200])
    data = json.loads(r.stdout) if r.stdout.strip() else {}
    return {o["Key"]: (o["Size"], o["LastModified"]) for o in data.get("Contents") or []}


def verify(plan, backend: str, cfg: dict, today: date, lister=list_prefix, max_age_days: int = 3):
    """([report lines], problem count)."""
    from backtest import offsite

    files, archives = offsite.expected_objects(plan, backend, today)
    tops = sorted({k.split("/")[0] for k in [*files, *archives]})
    remote: dict[str, tuple[int, str]] = {}
    for top in tops:
        remote.update(lister(cfg, top + "/"))
    lines, problems = [], 0
    groups: dict[str, list[str]] = {}
    for key in files:
        groups.setdefault(
            "/".join(key.split("/")[:3])
            if key.startswith(("recordings", "sensitive"))
            else key.split("/")[0],
            [],
        ).append(key)
    for group, keys in sorted(groups.items()):
        missing = [k for k in keys if k not in remote]
        differ = [k for k in keys if k in remote and remote[k][0] != files[k]]
        newest = max((remote[k][1] for k in keys if k in remote), default="")
        age = _age_days(newest)
        flag = "OK  " if not missing else "MISS"
        problems += bool(missing)
        lines.append(
            f"[{flag}] {group}: {len(keys) - len(missing)}/{len(keys)} files in the bucket"
            + (f", {len(differ)} differ in size (growing file?)" if differ else "")
            + (f", newest {age} d old" if newest else "")
        )
        for k in missing[:3]:
            lines.append(f"         missing: {k}")
        if len(missing) > 3:
            lines.append(f"         ... and {len(missing) - 3} more")
        if newest and age is not None and age > max_age_days:
            lines.append(f"[WARN] {group}: newest object is {age} days old")
    for key in archives:
        if key in remote:
            lines.append(
                f"[OK  ] {key}: {remote[key][0] / 1e6:,.1f} MB, uploaded {_age_days(remote[key][1])} d ago"
            )
        else:
            problems += 1
            lines.append(f"[MISS] {key}: not in the bucket")
    stray = [k for k in remote if k.startswith("recordings/data/ticks/") and k.endswith(".csv")]
    if stray:
        lines.append(
            f"[WARN] {len(stray)} uncompressed tick CSV(s) in the bucket (an old unconverted upload): {stray[0]}"
        )
    return lines, problems


def _age_days(iso: str):
    if not iso:
        return None
    t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return (datetime.now(UTC) - t).days


def main() -> int:
    from backtest import datasets, offsite

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--profile", help="AWS profile (default AWS_PROFILE from .env)")
    ap.add_argument("--no-sensitive", action="store_true")
    ap.add_argument("--max-age-days", type=int, default=3)
    args = ap.parse_args()
    cfg = offsite.settings()
    if args.profile:
        cfg["AWS_PROFILE"] = args.profile
    missing = [k for k in offsite.KEYS if not cfg.get(k)]
    if missing:
        print(f"S3 backup not configured: {', '.join(missing)} missing (.env)")
        return 1
    backend = os.path.join(ROOT, "backend")
    plan = datasets.backup_plan(backend, not args.no_sensitive)
    mem = offsite.memory_dir()
    if not args.no_sensitive and os.path.isdir(mem):
        plan.append((os.path.relpath(mem, backend), "sensitive/memory"))
    try:
        lines, problems = verify(
            plan, backend, cfg, datetime.now().date(), max_age_days=args.max_age_days
        )
    except RuntimeError as e:
        print(mask(f"could not list the bucket: {e}").replace(cfg["TICK_S3_BUCKET"], "<bucket>"))
        return 1
    print(mask("\n".join(lines)).replace(cfg["TICK_S3_BUCKET"], "<bucket>"))
    print(f"\n{problems} item(s) with something missing")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
