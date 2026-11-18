#!/bin/bash

# Start all services for ibclient

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
PIDFILE="$PROJECT_DIR/.pids"

start() {
    echo "Starting all services..."

    # Backend (FastAPI)
    cd "$PROJECT_DIR"
    source .venv/bin/activate
    fastapi dev backend/main.py &
    echo $! >> "$PIDFILE"
    echo "Backend started (PID: $!)"

    # Frontend (Vite)
    cd "$PROJECT_DIR/frontend"
    npm run dev &
    echo $! >> "$PIDFILE"
    echo "Frontend started (PID: $!)"

    # The MCP server is a stdio server: Claude Code launches it on demand from
    # .mcp.json. A background copy here would have no client and would hold a
    # second IB session on the same client id as Claude Code's copy.

    echo ""
    echo "All services started. PIDs saved to .pids"
}

stop_algos() {
    # Stop every running algo the way the dashboard's Stop does: SIGINT, so
    # it exits cleanly and its positions keep their broker stops (nothing is
    # flattened). Pid markers are written by the algos themselves.
    local stopped=0
    for marker in "$PROJECT_DIR"/backend/algo/logs/*.pid; do
        [ -e "$marker" ] || continue
        pid=$(cat "$marker" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            kill -INT "$pid" && echo "Stopping algo $(basename "$marker" .pid) ($pid)"
            stopped=$((stopped + 1))
        fi
    done
    [ "$stopped" -eq 0 ] && return
    for _ in $(seq 1 20); do  # up to 10 s for clean exits
        alive=0
        for marker in "$PROJECT_DIR"/backend/algo/logs/*.pid; do
            [ -e "$marker" ] || continue
            pid=$(cat "$marker" 2>/dev/null)
            [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && alive=1
        done
        [ "$alive" -eq 0 ] && return
        sleep 0.5
    done
    echo "Some algos are still exiting; check the dashboard."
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

    echo "All services stopped."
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
    restart)
        stop
        sleep 1
        start
        ;;
    *)
        echo "Usage: $0 {start|stop|restart|remote [session-name]}"
        exit 1
        ;;
esac