"""Off-machine copy of the recordings to S3 (`python -m backtest data --sync`).

What goes: everything ``datasets.backup_plan`` lists (recordings, market data, derived
results; sensitive ones under ``sensitive/``) plus Claude's memory folder
(``sensitive/memory/``). Not state, logs, ``.env``, keys or code. Rules, each tested:

- Finished days only: anything whose path contains today's New York date is
  skipped (a growing file would be re-uploaded every run, and a tick day's
  ``.csv`` would sit next to its later ``.csv.gz``).
- Never ``--delete``: the upload-only IAM profile can't, and a copy that follows
  the local folder would pass a local loss on to the backup.
- Settings from the environment or the repo's ``.env`` (``TICK_S3_BUCKET``,
  ``AWS_PROFILE``, ``AWS_REGION``): names only, the keys stay in
  ``~/.aws/credentials`` under that profile. No bucket set = nothing to do.
"""

import os
import subprocess
from datetime import date

from . import BACKEND_DIR, datasets

KEYS = ("TICK_S3_BUCKET", "AWS_PROFILE", "AWS_REGION")
ENV_FILE = os.path.join(os.path.dirname(BACKEND_DIR), ".env")


def settings(env_file: str = ENV_FILE, environ=None) -> dict[str, str]:
    """The three settings: the environment wins, then ``.env`` (only these names are read)."""
    environ = os.environ if environ is None else environ
    found = {k: environ[k] for k in KEYS if environ.get(k)}
    try:
        with open(env_file) as f:
            for line in f:
                name, sep, value = line.strip().partition("=")
                if sep and name in KEYS and name not in found and value.strip():
                    found[name] = value.strip().strip("'\"")
    except OSError:
        pass
    return found


def commands(
    plan: list[tuple[str, str]],
    backend: str,
    cfg: dict[str, str],
    today: date,
    dry_run: bool = False,
) -> list[list[str]]:
    """One ``aws s3`` command per plan item (folders: sync, files: cp)."""
    cmds = []
    for rel, prefix in plan:
        local = os.path.join(backend, rel)
        if str(today) in rel:
            continue
        key = prefix  # the plan already names the real file, not a glob
        dest = f"s3://{cfg['TICK_S3_BUCKET']}/{key}"
        if os.path.isdir(local):
            cmd = ["aws", "s3", "sync", local, dest, "--exclude", f"*{today}*", "--exclude", "*/.*"]
            cmd += ["--exclude", ".*"]
        elif os.path.isfile(local):
            cmd = ["aws", "s3", "cp", local, dest]
        else:
            continue
        cmd += [
            "--profile",
            cfg["AWS_PROFILE"],
            "--region",
            cfg["AWS_REGION"],
            "--only-show-errors",
        ]
        if dry_run:
            cmd.append("--dryrun")
        cmds.append(cmd)
    return cmds


def memory_dir() -> str:
    """Claude Code's memory folder of this repo: ``~/.claude/projects/<repo path with - for />/memory``."""
    slug = os.path.dirname(BACKEND_DIR).replace("/", "-")
    return os.environ.get("MEMORY_DIR") or os.path.expanduser(f"~/.claude/projects/{slug}/memory")


def run(
    today: date,
    dry_run: bool = False,
    include_sensitive: bool = True,
    backend: str = BACKEND_DIR,
    cfg: dict[str, str] | None = None,
    runner=subprocess.run,
    memory: str | None = None,
) -> tuple[bool, list[str]]:
    """(all ok, report lines). Missing settings are a skip, not a failure."""
    cfg = settings() if cfg is None else cfg
    missing = [k for k in KEYS if not cfg.get(k)]
    if missing:
        return True, [f"skipped: {', '.join(missing)} not set (.env)"]
    plan = datasets.backup_plan(backend, include_sensitive)
    memory = memory_dir() if memory is None else memory
    if include_sensitive and memory and os.path.isdir(memory):
        plan.append((os.path.relpath(memory, backend), "sensitive/memory"))
    lines, ok = [], True
    for cmd in commands(plan, backend, cfg, today, dry_run):
        r = runner(cmd, capture_output=True, text=True, timeout=3600)
        status = "ok" if r.returncode == 0 else f"FAILED ({r.returncode})"
        lines.append(f"{status}: {cmd[3]} -> {cmd[4]}")
        if r.returncode:
            ok = False
            lines.append("    " + (r.stderr or r.stdout).strip().replace("\n", "\n    "))
    return ok, lines or ["nothing to upload"]
