#!/bin/bash
# The private algos (backend/algo/private/, their own git repository) checked against THIS checkout's
# public code: lint, format, their registry, their tests. Does nothing when there are none, so it is
# silent on GitHub and in a fresh clone. ci_check.sh runs it; a worktree has no private folder of its
# own, so it takes the main checkout's (PRIVATE_ALGOS=<folder> names another, e.g. a branch's worktree).
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MAIN="$(git -C "$ROOT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"
MAIN="${MAIN:+$(dirname "$MAIN")}"

DIR="${PRIVATE_ALGOS:-$ROOT/backend/algo/private}"
if [ -z "${PRIVATE_ALGOS:-}" ] && [ ! -d "$DIR" ] && [ -n "$MAIN" ]; then
    DIR="$MAIN/backend/algo/private"
fi
if [ -z "$(find "$DIR" -name '*.py' -not -path '*/.*' 2>/dev/null | head -n 1)" ]; then
    echo "no private algos"
    exit 0
fi
DIR="$(cd "$DIR" && pwd)"

BIN=""
for venv in "$ROOT/.venv/bin" "$MAIN/.venv/bin"; do
    if [ -x "$venv/python" ]; then BIN="$venv/"; break; fi
done

version() {  # version REPO -> its commit, marked when there are uncommitted changes
    local top sha
    top="$(git -C "$1" rev-parse --show-toplevel 2>/dev/null)" || { echo "not in git"; return; }
    sha="$(git -C "$1" rev-parse --short HEAD 2>/dev/null || echo "no commit")"
    [ -n "$(git -C "$top" status --porcelain 2>/dev/null)" ] && sha="$sha + uncommitted"
    echo "$sha"
}
PRIVATE_AT="not in git"
[ -e "$DIR/.git" ] && PRIVATE_AT="$(version "$DIR")"

cd "$ROOT" || exit 1
# This checkout's code comes first, whatever the private scripts append to the path themselves
# (backend/tests: some public test helpers say `from conftest import ...`)
export PYTHONDONTWRITEBYTECODE=1
export PRIVATE_ALGOS="$DIR" TEST_PRIVATE_ALGOS="$DIR"
SCRIPTS="$(PYTHONPATH="$ROOT/backend" "${BIN}python" -c \
    'from app.core.private_algos import REGISTRY; print(":".join(REGISTRY.folders()))')" || exit 1
export PYTHONPATH="$ROOT/backend:$ROOT/backend/algo:$ROOT/backend/tests${SCRIPTS:+:$SCRIPTS}${PYTHONPATH:+:$PYTHONPATH}"

"${BIN}ruff" check --no-cache --no-respect-gitignore --config "$ROOT/ruff.toml" "$DIR" || exit 1
"${BIN}ruff" format --no-cache --check --no-respect-gitignore --config "$ROOT/ruff.toml" "$DIR" || exit 1
"${BIN}python" - "$DIR" <<'PY' || exit 1
import os, sys

from app.core.algo_versions import history_problem
from app.core.private_algos import REGISTRY

folder = sys.argv[1]
if REGISTRY.problems:
    sys.exit("; ".join(REGISTRY.problems))
if missing := [e["key"] for e in REGISTRY.entries if not os.path.isfile(os.path.join(folder, e["script"]))]:
    sys.exit(f"registry.json: no script for {missing}")
# The app leaves a malformed history out without a word, and the scorecard then mixes versions
for e in REGISTRY.entries:
    if "versions" in e and (problem := history_problem(e["versions"])):
        sys.exit(f"registry.json: versions of {e['key']}: {problem}")
PY

TESTED="no tests of their own"
if [ -d "$DIR/tests" ]; then
    # The public fixtures (tests.conftest) keep logs and ledgers out of the real folders: a test
    # that wrote a ledger there would have a real algo adopt made-up positions
    "${BIN}python" -m pytest -n "${PYTEST_JOBS:-4}" -p no:cacheprovider -p tests.conftest --rootdir "$ROOT" -c "$ROOT/pytest.ini" "$DIR/tests" || exit 1
    TESTED="tests passed"
fi
echo "private algos $PRIVATE_AT with public $(version "$ROOT"): $TESTED"
