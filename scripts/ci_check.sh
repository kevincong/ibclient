#!/usr/bin/env bash
# The CI gates, locally: the same commands as .github/workflows/ci.yml's backend job (and with
# --frontend its frontend job), in order, stopping at the first that fails.
#
#   scripts/ci_check.sh              # ruff check, ruff format --check, mypy, pytest, its coverage
#   scripts/ci_check.sh --frontend   # + npm ci, lint, build, e2e:mock in frontend/
#
# Each step's output goes to a file; a passing step prints its last line, a failing one its last
# 30 lines, and the script exits with that step's exit code. Use it instead of chaining the
# commands through `| tail`, which reports tail's exit code and has hidden a ruff error before.
# Runs from the repo root of the checkout it lives in (worktrees included), with that checkout's
# .venv if it has one, else the main checkout's, else the tools on PATH.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 2

FRONTEND=0
for arg in "$@"; do
    case "$arg" in
        --frontend) FRONTEND=1 ;;
        -h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option: $arg (try --help)" >&2; exit 2 ;;
    esac
done

BIN=""
if [ -x "$ROOT/.venv/bin/python" ]; then
    BIN="$ROOT/.venv/bin/"
else
    # A worktree has no venv of its own: use the main checkout's.
    MAIN="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"
    if [ -n "$MAIN" ] && [ -x "$(dirname "$MAIN")/.venv/bin/python" ]; then
        BIN="$(dirname "$MAIN")/.venv/bin/"
    fi
fi

OUT="$(mktemp -d "${TMPDIR:-/tmp}/ci_check.XXXXXX")"
N=0

step() {  # step NAME COMMAND...
    local name="$1"; shift
    N=$((N + 1))
    local log="$OUT/$N.log"
    local start=$SECONDS
    "$@" >"$log" 2>&1
    local rc=$?
    local took=$((SECONDS - start))
    if [ $rc -ne 0 ]; then
        echo "FAIL  $name (exit $rc, ${took}s)"
        tail -n 30 "$log" | sed 's/^/      /'
        echo "full output: $log"
        exit $rc
    fi
    echo "PASS  $name (${took}s): $(grep -v '^[[:space:]]*$' "$log" | tail -n 1)"
}

step "ruff check" "${BIN}ruff" check backend scripts research/judges research/agents research/check_registry.py
step "ruff format" "${BIN}ruff" format --check backend scripts
step "mypy" "${BIN}mypy"
step "pytest" "${BIN}coverage" run -m pytest -n 4 --dist worksteal
step "coverage data" "${BIN}coverage" combine -q
step "coverage" "${BIN}coverage" report
step "private algos" "$ROOT/scripts/private_check.sh"
if [ $FRONTEND -eq 1 ]; then
    step "npm ci" npm --prefix frontend ci --no-audit --no-fund
    step "frontend lint" npm --prefix frontend run lint
    step "frontend build" npm --prefix frontend run build
    step "frontend e2e:mock" npm --prefix frontend run e2e:mock
fi
echo "all $N passed"
rm -rf "$OUT"
