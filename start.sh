#!/bin/bash

# Start all services for ibclient

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
PIDFILE="$PROJECT_DIR/.pids"
# Server output goes to files here (git-ignored), not to whoever ran this
# script: a closed terminal took the backend's log with it, and a caller that
# captures the output (a deploy from a script) waited until the servers died.
LOG_DIR="$PROJECT_DIR/logs"
# The algos `stop` stopped, one "<key> [SESSION,...]" line each, until
# `resume` restarts them: 12-02 a `stop` left every algo down for 53 min
# because `start` / `restart` / `deploy` don't start algos (by design: a stop
# can be deliberate) and nothing said so.
STOPPED_ALGOS="$LOG_DIR/stopped_algos.txt"
# The private algos: a git repository of their own, deployed together with this one
PRIVATE_DIR="$PROJECT_DIR/backend/algo/private"
BACKEND_URL="${BACKEND_URL:-http://localhost:8000}"

python_bin() {
    if [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
        echo "$PROJECT_DIR/.venv/bin/python"
    else
        echo python3
    fi
}

open_log() {
    # The previous start's log is kept as <name>.prev.log.
    local log="$LOG_DIR/$1.log"
    mkdir -p "$LOG_DIR"
    [ -s "$log" ] && mv "$log" "$LOG_DIR/$1.prev.log"
    echo "--- started $(date '+%Y-%m-%d %H:%M:%S') ---" > "$log"
    echo "$log"
}

start() {
    echo "Starting all services..."
    local log

    # Backend (FastAPI)
    cd "$PROJECT_DIR"
    source .venv/bin/activate
    log=$(open_log backend)
    # Reload only on the backend's own code: backend/ minus the algos and agents (separate
    # processes), the tests, and the research output and data under backtest/.
    # `fastapi dev` watched the whole project, so a research script written to
    # backtest/results or research/ restarted the live backend and its IB session.
    # uvicorn needs each excluded folder to exist (absolute path): a missing one
    # is read as a glob pattern and stops it at startup.
    local reload_args=(--reload --reload-dir "$PROJECT_DIR/backend")
    for dir in agents algo tests backtest/results backtest/data; do
        mkdir -p "$PROJECT_DIR/backend/$dir"
        reload_args+=(--reload-exclude "$PROJECT_DIR/backend/$dir")
    done
    nohup uvicorn main:app --app-dir backend --host 127.0.0.1 --port 8000 "${reload_args[@]}" \
        >> "$log" 2>&1 < /dev/null &
    echo $! >> "$PIDFILE"
    echo "Backend started (PID: $!), log: logs/backend.log"

    # Frontend (Vite)
    cd "$PROJECT_DIR/frontend"
    log=$(open_log frontend)
    nohup npm run dev >> "$log" 2>&1 < /dev/null &
    echo $! >> "$PIDFILE"
    echo "Frontend started (PID: $!), log: logs/frontend.log"

    # The MCP server is a stdio server: Claude Code launches it on demand from
    # .mcp.json. A background copy here would have no client and would hold a
    # second IB session on the same client id as Claude Code's copy.

    echo ""
    echo "All services started. PIDs saved to .pids"
    stopped_notice
}

stopped_notice() {
    # Algos aren't started with the servers: say which ones `stop` stopped.
    [ -s "$STOPPED_ALGOS" ] || return 0
    echo ""
    echo "NOT RUNNING: $(grep -c -v '^#' "$STOPPED_ALGOS") algo(s) stopped by './start.sh stop'" \
        "($(sed -n 's/^# stopped //p' "$STOPPED_ALGOS")): $(grep -v '^#' "$STOPPED_ALGOS" | cut -d' ' -f1 | tr '\n' ' ')"
    echo "Start them again with: ./start.sh resume"
}

save_stopped() {
    # Before stopping: the running algos, with the sessions of those whose
    # sessions are configurable (from /algos/; just the keys if the backend
    # doesn't answer), so `resume` starts them the way they ran.
    local keys=("$@") rows
    rows=$(curl -s --max-time 5 "$BACKEND_URL/algos/" | "$(python_bin)" -c '
import json, sys
try:
    for a in json.load(sys.stdin)["data"]:
        if a.get("running"):
            s = a.get("active_sessions") if a.get("configurable_sessions") else None
            print(" ".join([a["key"]] + ([",".join(s)] if s else [])))
except Exception:
    pass
' 2>/dev/null)
    mkdir -p "$LOG_DIR"
    {
        echo "# stopped $(date '+%Y-%m-%d %H:%M:%S')"
        for key in "${keys[@]}"; do
            line=$(printf '%s\n' "$rows" | awk -v k="$key" '$1 == k' | head -1)
            echo "${line:-$key}"
        done
    } > "$STOPPED_ALGOS"
}

is_running() {
    curl -s --max-time 10 "$BACKEND_URL/algos/" | "$(python_bin)" -c '
import json, sys
try:
    rows = json.load(sys.stdin)["data"]
except Exception:
    sys.exit(1)
sys.exit(0 if any(a.get("key") == sys.argv[1] and a.get("running") for a in rows) else 1)
' "$1" 2>/dev/null
}

resume() {
    # Start the algos the last `stop` stopped, through the backend (each with
    # its registry run_env, as the dashboard's Start does).
    if [ ! -s "$STOPPED_ALGOS" ]; then
        echo "No algos to resume: nothing was stopped by './start.sh stop'."
        return 0
    fi
    wait_healthy || { echo "Backend not ready; nothing started."; return 1; }
    local failed=() key sessions body code
    while read -r key sessions; do
        [ -z "$key" ] || [ "${key:0:1}" = "#" ] && continue
        body='{}'
        [ -n "$sessions" ] && body="{\"sessions\": [\"${sessions//,/\", \"}\"]}"
        code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 30 -X POST \
            -H 'Content-Type: application/json' -d "$body" "$BACKEND_URL/algos/$key/start")
        if [ "$code" = "200" ]; then
            echo "Started $key${sessions:+ ($sessions)}"
        elif is_running "$key"; then
            echo "$key is already running"
        else
            echo "FAILED to start $key (HTTP $code)"
            failed+=("$key${sessions:+ $sessions}")
        fi
    done < "$STOPPED_ALGOS"
    if [ ${#failed[@]} -eq 0 ]; then
        rm -f "$STOPPED_ALGOS"
        echo "All stopped algos are running again."
    else
        { echo "# stopped $(sed -n 's/^# stopped //p' "$STOPPED_ALGOS")"; printf '%s\n' "${failed[@]}"; } \
            > "$STOPPED_ALGOS.tmp" && mv "$STOPPED_ALGOS.tmp" "$STOPPED_ALGOS"
        echo "Not started: ${failed[*]} (still listed for ./start.sh resume)"
        return 1
    fi
}

stop_algos() {
    # Stop every running algo the way the dashboard's Stop does: SIGINT, so
    # it exits cleanly and its positions keep their broker stops (nothing is
    # flattened). Pid markers are written by the algos themselves.
    local stopped=0 running=()
    for marker in "$PROJECT_DIR"/backend/algo/logs/*.pid; do
        [ -e "$marker" ] || continue
        pid=$(cat "$marker" 2>/dev/null)
        [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && running+=("$(basename "$marker" .pid)")
    done
    [ ${#running[@]} -eq 0 ] && return
    save_stopped "${running[@]}"
    for marker in "$PROJECT_DIR"/backend/algo/logs/*.pid; do
        [ -e "$marker" ] || continue
        pid=$(cat "$marker" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            kill -INT "$pid" && echo "Stopping algo $(basename "$marker" .pid) ($pid)"
            stopped=$((stopped + 1))
        fi
    done
    echo "Saved the stopped algos to logs/stopped_algos.txt: './start.sh resume' starts them again."
    [ "$stopped" -eq 0 ] && return
    # An algo first finishes an order in progress (an entry waiting for its fill, a stop being
    # replaced), for up to 25 s (ORDER_WORK_WAIT_S in algo/utils/runtime.py), and needs the
    # backend for that: it is stopped next, so wait longer than they do.
    local wait=${ALGO_STOP_WAIT:-30} left
    for _ in $(seq 1 $((wait * 2))); do
        left=()
        for marker in "$PROJECT_DIR"/backend/algo/logs/*.pid; do
            [ -e "$marker" ] || continue
            pid=$(cat "$marker" 2>/dev/null)
            [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && left+=("$(basename "$marker" .pid)")
        done
        [ ${#left[@]} -eq 0 ] && return
        sleep 0.5
    done
    echo "Still running after $wait s: ${left[*]}. Check their orders and stops in TWS."
}

wait_port_free() {
    # A killed server finishes its open requests first and keeps its port
    # meanwhile. Starting the next one then fails ("Address already in use")
    # and leaves no backend at all, so the algos' software stops go blind.
    # 20 s covers an order waiting for its fill; then force it.
    local port=$1 wait=${STOP_WAIT:-20} pids
    for _ in $(seq 1 $((wait * 2))); do
        [ -z "$(lsof -ti "tcp:$port" -sTCP:LISTEN)" ] && return
        sleep 0.5
    done
    pids=$(lsof -ti "tcp:$port" -sTCP:LISTEN)
    echo "Port $port still in use after $wait s; force-killing" $pids
    kill -9 $pids 2>/dev/null
    sleep 0.5
}

stop() {
    echo "Stopping all services..."

    if [ -f "$PIDFILE" ]; then
        while read -r pid; do
            if kill -0 "$pid" 2>/dev/null; then
                kill "$pid"
                echo "Killed process $pid"
            fi
        done < "$PIDFILE"
        rm "$PIDFILE"
    fi

    # Also kill by port as fallback. Only the process LISTENING on the port:
    # a bare `lsof -ti:8000` also lists every client connected to it, which
    # includes the running algos (HTTP clients of the backend) and would
    # kill them on every restart.
    # Backend (port 8000)
    lsof -ti tcp:8000 -sTCP:LISTEN | xargs kill 2>/dev/null && echo "Killed process on port 8000"
    # Frontend (port 5173)
    lsof -ti tcp:5173 -sTCP:LISTEN | xargs kill 2>/dev/null && echo "Killed process on port 5173"
    wait_port_free 8000
    wait_port_free 5173

    echo "All services stopped."
}

deploy_check() {
    # What a deploy would change, in this repository and in the private algos' own one
    # (backend/algo/private, when it is a clone). Exit 0 = safe to fast-forward, 1 = refused,
    # 2 = nothing incoming in either.
    check_pull "$PROJECT_DIR"
    local public=$?
    [ "$public" -eq 1 ] && return 1
    has_private || return "$public"
    echo "Private algos:"
    check_pull "$PRIVATE_DIR"
    local private=$?
    [ "$private" -eq 1 ] && return 1
    [ "$public" -eq 2 ] && [ "$private" -eq 2 ] && return 2
    return 0
}

has_private() {
    [ -e "$PRIVATE_DIR/.git" ] && git -C "$PRIVATE_DIR" remote get-url origin >/dev/null 2>&1
}

check_pull() {
    # Refuse a pull that could delete local, git-ignored state. Git treats
    # ignored files as expendable: if an incoming commit puts a tracked file
    # or symlink at a path that is an ignored folder here (backtest data,
    # results, algo logs), the checkout deletes that folder's contents. That
    # is how backend/backtest/data was lost on 2026-11-23. $1 = the repository.
    # Exit 0 = safe to fast-forward, 1 = refused, 2 = up to date; prints what would change.
    cd "$1" || return 1
    local branch
    branch=$(git rev-parse --abbrev-ref HEAD)
    if [ "$branch" != "main" ]; then
        echo "Not on main (on $branch): the platform runs from main's checkout."
        return 1
    fi
    if ! git diff --cached --quiet; then
        echo "Staged changes; commit or unstage them first."
        return 1
    fi
    git fetch -q origin main || { echo "git fetch failed"; return 1; }
    if ! git merge-base --is-ancestor HEAD origin/main; then
        echo "main has local commits that aren't on origin/main: not a fast-forward."
        return 1
    fi
    local incoming
    # --no-renames: a renamed file counts under its old name too (local edits, frozen.md5)
    incoming=$(git diff --name-only --no-renames HEAD origin/main)
    if [ -z "$incoming" ]; then
        echo "Already up to date."
        return 2
    fi
    echo "Incoming ($(git rev-list --count HEAD..origin/main) commits):"
    git diff --stat HEAD origin/main | tail -25
    local bad=0 path
    # Local edits survive a fast-forward unless the pull changes the same
    # file (git would refuse halfway); only those block the deploy.
    local edited
    edited=$(git diff --name-only)
    if [ -n "$edited" ]; then
        while IFS= read -r path; do
            if grep -qxF -- "$path" <<< "$incoming"; then
                echo "REFUSED: $path has uncommitted changes and the pull changes it too."
                bad=1
            else
                echo "Kept: $path has uncommitted changes the pull doesn't touch."
            fi
        done <<< "$edited"
    fi
    while IFS= read -r path; do
        if git check-ignore -q --no-index -- "$path"; then
            echo "REFUSED: $path is git-ignored here; pulling it could delete local state."
            bad=1
        fi
        if [ "$(git ls-tree origin/main -- "$path" | awk '{print $1}')" = "120000" ]; then
            echo "REFUSED: $path arrives as a symlink."
            bad=1
        fi
    done <<< "$incoming"
    [ "$1" = "$PROJECT_DIR" ] && frozen_notice "$incoming"
    [ "$bad" -eq 0 ] || return 1
    return 0
}

frozen_notice() {
    # A pre-registered judge refuses to run when a file it was frozen with
    # changed (backend/backtest/results/after_close/frozen.md5, local and
    # git-ignored: "<md5>  repo/<path>" lines, '#' comments). Name the
    # incoming files listed there, so the evidence for a refreeze (output
    # identical before and after) is gathered at the deploy, not hours later
    # when a readiness check flags it. Informational: never refuses.
    local list="$PROJECT_DIR/backend/backtest/results/after_close/frozen.md5" path
    [ -f "$list" ] || return 0
    while IFS= read -r path; do
        [ -n "$path" ] || continue
        if grep -v '^#' "$list" | awk '{print $2}' | grep -qxF -- "repo/$path"; then
            echo "FROZEN: $path is listed in frozen.md5: a judge reading it refuses until it is refrozen; gather the evidence (output identical before and after) now."
        fi
    done <<< "$1"
}

wait_healthy() {
    # Poll /health until the backend answers (up to 90 s), then print it.
    local body=""
    for _ in $(seq 1 45); do
        body=$(curl -s --max-time 3 "$BACKEND_URL/health") && [ -n "$body" ] && break
        sleep 2
    done
    if [ -z "$body" ]; then
        echo "Backend did not answer /health within 90 s."
        return 1
    fi
    echo "$body" | "$(python_bin)" -c '
import json, sys
d = json.load(sys.stdin)
md = d.get("market_data") or {}
print("health: mode=%s ib_connected=%s session=%s market_data.live=%s" % (
    d.get("mode"), d.get("ib_connected"), d.get("session"), md.get("live")))
sys.exit(0 if d.get("ib_connected") else 3)'
}

test_together() (
    # The private algos' checks against the public code, both as the deploy would leave them,
    # in temporary worktrees, one inside the other as here: nothing the platform runs is touched until they pass.
    tmp="$(mktemp -d)" && [ -n "$tmp" ] || { echo "No temporary folder."; exit 1; }
    trap 'git -C "$PRIVATE_DIR" worktree remove --force "$tmp/public/backend/algo/private" 2>/dev/null
          git -C "$PROJECT_DIR" worktree remove --force "$tmp/public" 2>/dev/null
          rm -f "$tmp/out"; rmdir "$tmp"' EXIT  # nothing recursive: only what was made here
    git -C "$PROJECT_DIR" worktree add -q --detach "$tmp/public" origin/main &&
        git -C "$PRIVATE_DIR" worktree add -q --detach "$tmp/public/backend/algo/private" origin/main || exit 1
    echo "Testing the private algos with the new code (about a minute)..."
    if ! PRIVATE_ALGOS="$tmp/public/backend/algo/private" bash "$tmp/public/scripts/private_check.sh" > "$tmp/out" 2>&1; then
        tail -n 40 "$tmp/out"
        echo "REFUSED: the private algos' checks fail with the new code."
        exit 1
    fi
    tail -n 1 "$tmp/out"
)

deploy() {
    # Pick up merged PRs, public and private: check the pulls are safe and that the two fit
    # together, fast-forward both, restart backend + frontend (running algos keep running and
    # reconnect), and check /health.
    deploy_check
    case $? in
        0) ;;
        2) return 0 ;;
        *) echo "Not deployed."; return 1 ;;
    esac
    if has_private; then
        test_together || { echo "Not deployed."; return 1; }
        git -C "$PRIVATE_DIR" merge -q --ff-only origin/main ||
            { echo "Fast-forward of the private algos failed; not deployed."; return 1; }
        echo "Private algos now at $(git -C "$PRIVATE_DIR" log --oneline -1)"
    fi
    cd "$PROJECT_DIR" || return 1
    local before
    before=$(git rev-parse HEAD)
    git merge -q --ff-only origin/main || { echo "Fast-forward failed; not deployed."; return 1; }
    echo "Now at $(git log --oneline -1)"
    if ! git diff --quiet "$before" HEAD -- start.sh; then
        # This shell still runs the functions it read before the pull: restart
        # with the new script, or a change to how the servers start waits for
        # the next restart (12-02: #269's reload settings needed a second one).
        echo "start.sh changed: restarting with the new one."
        exec bash "$PROJECT_DIR/start.sh" deploy-restart
    fi
    deploy_restart
}

deploy_restart() {
    # The second half of a deploy: restart the servers and report.
    stop
    sleep 1
    start
    wait_healthy || return 1
    stale_algos
    echo "MCP servers still run the old code: reopen the Claude app or run /mcp."
}

stale_algos() {
    # Running algos whose pinned run_env or imported code changed in this deploy
    # keep the old values / code until they restart (an algo reads both once).
    curl -s --max-time 10 "$BACKEND_URL/algos/" | "$(python_bin)" -c '
import json, sys
try:
    algos = json.load(sys.stdin)["data"]
except Exception:
    sys.exit()
for a in algos:
    for name, v in (a.get("run_env_stale") or {}).items():
        old, new = v.get("running") or "", v.get("current") or ""
        if "," in old + new:  # symbol lists: just what changed
            o, n = set(old.split(",")) - {""}, set(new.split(",")) - {""}
            change = " ".join(["+" + s for s in sorted(n - o)] + ["-" + s for s in sorted(o - n)])
        else:
            change = "%s -> %s" % (old or "(unset)", new or "(unset)")
        print("RESTART TO APPLY: %s %s %s" % (a.get("key"), name, change))
    code = a.get("code_stale") or []
    if code:
        names = [c.rsplit("/", 1)[-1] for c in code]
        print("RESTART TO APPLY: %s runs old code of %d file(s): %s" % (a.get("key"), len(code), " ".join(names)))
' 2>/dev/null
}

remote() {
    # Trade from the Claude phone app: an interactive Claude Code session on
    # this Mac, reachable through Remote Control, with the project's IBKR MCP
    # tools (.mcp.json). Nothing is exposed to the internet; the session runs
    # here and the phone drives it.
    cd "$PROJECT_DIR"
    if ! command -v claude >/dev/null 2>&1; then
        echo "Claude Code (claude) is not installed or not on PATH."
        exit 1
    fi
    if ! nc -z 127.0.0.1 7497 2>/dev/null && ! nc -z 127.0.0.1 7496 2>/dev/null; then
        echo "Warning: TWS/IB Gateway doesn't look like it's running (ports 7497/7496)."
        echo "Start it and log in first, or the IBKR tools won't connect."
    fi
    echo "Keeping this Mac awake for the session (caffeinate; Ctrl+C to end)..."
    # -i idle, -m disk, -s system sleep (on AC power); the display may sleep.
    exec caffeinate -ims claude --remote-control "${1:-ibkr-desk}"
}

case "$1" in
    remote)
        remote "$2"
        ;;
    start)
        start
        ;;
    stop)
        # Stopping the platform stops the algos too (positions keep their
        # broker stops); a restart keeps them running, and they reconnect.
        stop_algos
        stop
        ;;
    deploy)
        deploy
        ;;
    deploy-check)
        deploy_check
        ;;
    resume)
        # start the algos the last `stop` stopped (the servers must be up)
        resume
        ;;
    deploy-restart)
        # used by deploy after a pull that changed this script
        deploy_restart
        ;;
    logs)
        # Follow the servers' output (Ctrl+C stops following, not the servers).
        tail -n 50 -F "$LOG_DIR/backend.log" "$LOG_DIR/frontend.log"
        ;;
    restart)
        # Waits for /health like deploy: start returns before uvicorn answers, and a check
        # run right after it read a refused connection as an empty body (12-05 07:52).
        stop
        sleep 1
        start
        wait_healthy
        ;;
    *)
        echo "Usage: $0 {start|stop|restart|resume|deploy|deploy-check|logs|remote [session-name]}"
        exit 1
        ;;
esac