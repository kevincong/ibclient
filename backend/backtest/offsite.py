"""Off-machine copy of the recordings to S3 (`python -m backtest data --sync`).

What goes: everything ``datasets.backup_plan`` lists (recordings, market data, derived
results; sensitive ones under ``sensitive/``) plus Claude's memory folder
(``sensitive/memory/``) and the git-ignored private folders, ``backend/algo/private`` and
``research/private`` (``sensitive/private/``). Not state, logs, ``.env``, keys or code. Rules, each tested:

- Finished days only: anything whose path contains today's New York date is
  skipped (a growing file would be re-uploaded every run, and a tick day's
  ``.csv`` would sit next to its later ``.csv.gz``).
- ``market/`` and ``derived/`` are static sets of thousands of small text files (5-8x
  smaller gzipped): one ``<name>.tar.gz`` each, rebuilt and uploaded only when the set's
  signature (file count, bytes, newest mtime) differs from the last upload. Paths inside the
  archive are relative to ``backend/``, so extracting there puts the files back in place.
- Never ``--delete``: the upload-only IAM profile can't, and a copy that follows
  the local folder would pass a local loss on to the backup.
- Settings from the environment or the repo's ``.env`` (``TICK_S3_BUCKET``,
  ``AWS_PROFILE``, ``AWS_REGION``): names only, the keys stay in
  ``~/.aws/credentials`` under that profile. No bucket set = nothing to do.
"""

import json
import os
import subprocess
import tarfile
import tempfile
from datetime import date

from . import BACKEND_DIR, datasets
from .redact import mask

KEYS = ("TICK_S3_BUCKET", "AWS_PROFILE", "AWS_REGION")
STATE_FILE = os.path.join(
    BACKEND_DIR, "backtest", "data", ".s3_archives.json"
)  # a dotfile: never backed up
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
            if (
                rel == "backtest/data/ticks"
            ):  # only converted days: a CSV is a day still open or waiting
                cmd += ["--exclude", "*.csv", "--exclude", "*.tmp"]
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


def _files(local: str, today: date) -> list[str]:
    """The files of an item that an archive holds: no dotfiles, nothing dated today."""
    if os.path.isfile(local):
        return [local]
    found = []
    for root, dirs, names in os.walk(local):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and str(today) not in d)
        found += [
            os.path.join(root, n)
            for n in sorted(names)
            if not n.startswith(".") and str(today) not in n
        ]
    return found


def signature(files: list[str]) -> list[int]:
    stats = [os.stat(f) for f in files]
    return [len(files), sum(s.st_size for s in stats), max(s.st_mtime_ns for s in stats)]


def _load_state(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except OSError, ValueError:
        return {}


def _save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def archive(
    rel: str,
    key: str,
    backend: str,
    cfg: dict[str, str],
    today: date,
    dry_run: bool,
    runner,
    state: dict,
) -> tuple[bool, str]:
    """Upload one item as ``<key>`` (a .tar.gz) if it changed since the last upload."""
    files = (
        _files(os.path.join(backend, rel), today)
        if os.path.exists(os.path.join(backend, rel))
        else []
    )
    if not files:
        return True, f"skipped (nothing to archive): {rel}"
    sig = signature(files)
    if state.get(key) == sig:
        return True, f"unchanged: {rel}"
    dest = f"s3://{cfg['TICK_S3_BUCKET']}/{key}"
    if dry_run:
        return (
            True,
            f"ok (would upload {sig[0]} files, {sig[1] / 1e6:,.1f} MB raw): {rel} -> {dest}",
        )
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "a.tar.gz")
        with tarfile.open(path, "w:gz", compresslevel=6) as tar:
            for f in files:
                tar.add(f, arcname=os.path.relpath(f, backend), recursive=False)
        cmd = ["aws", "s3", "cp", path, dest, "--profile", cfg["AWS_PROFILE"]]
        cmd += ["--region", cfg["AWS_REGION"], "--only-show-errors"]
        r = runner(cmd, capture_output=True, text=True, timeout=3600)
        if r.returncode:
            return False, f"FAILED ({r.returncode}): {rel} -> {dest}\n    " + (
                r.stderr or r.stdout
            ).strip()  # masked with the rest of the report in run()
        size = os.path.getsize(path)
    state[key] = sig
    return (
        True,
        f"ok ({sig[0]} files, {sig[1] / 1e6:,.1f} -> {size / 1e6:,.1f} MB): {rel} -> {dest}",
    )


def sync_files(local: str, rel: str, today: date) -> dict[str, int]:
    """{path relative to the item: size} of what ``aws s3 sync`` of a folder uploads: no dotfiles,
    nothing dated today, and for the tick folder only converted days (the same rules as
    ``commands``, so ``scripts/verify_backup.py`` checks exactly what the sync promises)."""
    found = {}
    for root, dirs, names in os.walk(local):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for n in names:
            path = os.path.join(root, n)
            sub = os.path.relpath(path, local)
            if n.startswith(".") or str(today) in sub:
                continue
            if rel == "backtest/data/ticks" and n.endswith((".csv", ".tmp")):
                continue
            found[sub] = os.path.getsize(path)
    return found


def expected_objects(
    plan: list[tuple[str, str]], backend: str, today: date
) -> tuple[dict[str, int], list[str]]:
    """({object key: size} for the per-file items, [keys] of the archives) a full sync leaves."""
    files, archives = {}, []
    for rel, key in plan:
        local = os.path.join(backend, rel)
        if str(today) in rel:
            continue
        if key.endswith(".tar.gz"):
            if os.path.exists(local):
                archives.append(key)
        elif os.path.isdir(local):
            for sub, size in sync_files(local, rel, today).items():
                files[f"{key}/{sub}"] = size
        elif os.path.isfile(local):
            files[key] = os.path.getsize(local)
    return files, archives


def memory_dir() -> str:
    """Claude Code's memory folder of this repo: ``~/.claude/projects/<repo path with - for />/memory``."""
    slug = os.path.dirname(BACKEND_DIR).replace("/", "-")
    return os.environ.get("MEMORY_DIR") or os.path.expanduser(f"~/.claude/projects/{slug}/memory")


def private_dirs(backend: str = BACKEND_DIR) -> list[tuple[str, str]]:
    """The git-ignored private folders (own algos, open research) and their bucket prefixes:
    not in git, so this copy is their only one off the machine."""
    return [
        (os.path.join(backend, "algo", "private"), "sensitive/private/algo"),
        (
            os.path.join(os.path.dirname(backend), "research", "private"),
            "sensitive/private/research",
        ),
    ]


def run(
    today: date,
    dry_run: bool = False,
    include_sensitive: bool = True,
    backend: str = BACKEND_DIR,
    cfg: dict[str, str] | None = None,
    runner=subprocess.run,
    memory: str | None = None,
    state_file: str = STATE_FILE,
    private: list[tuple[str, str]] | None = None,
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
    for folder, key in private_dirs(backend) if private is None else private:
        if include_sensitive and os.path.isdir(folder):
            plan.append((os.path.relpath(folder, backend), key))
    lines, ok = [], True
    state = _load_state(state_file)
    for rel, key in [p for p in plan if p[1].endswith(".tar.gz")]:
        if str(today) in rel:
            continue
        good, line = archive(rel, key, backend, cfg, today, dry_run, runner, state)
        ok &= good
        lines.append(line)
        if good and not dry_run:
            _save_state(state_file, state)  # keep progress if a later item fails
    plan = [p for p in plan if not p[1].endswith(".tar.gz")]
    for cmd in commands(plan, backend, cfg, today, dry_run):
        r = runner(cmd, capture_output=True, text=True, timeout=3600)
        status = "ok" if r.returncode == 0 else f"FAILED ({r.returncode})"
        lines.append(f"{status}: {cmd[3]} -> {cmd[4]}")
        if r.returncode:
            ok = False
            lines.append("    " + mask((r.stderr or r.stdout).strip()).replace("\n", "\n    "))
    bucket = cfg[
        "TICK_S3_BUCKET"
    ]  # the report is read in logs and chat: no bucket, account or home path
    return ok, [mask(line).replace(bucket, "<bucket>") for line in lines] or ["nothing to upload"]
