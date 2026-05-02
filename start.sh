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

    # MCP Server
    cd "$PROJECT_DIR"
    python backend/mcp_server.py &
    echo $! >> "$PIDFILE"
    echo "MCP Server started (PID: $!)"

    echo ""
    echo "All services started. PIDs saved to .pids"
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

    # Also kill by port as fallback
    # Backend (port 8000)
    lsof -ti:8000 | xargs kill 2>/dev/null && echo "Killed process on port 8000"
    # Frontend (port 5173)
    lsof -ti:5173 | xargs kill 2>/dev/null && echo "Killed process on port 5173"

    echo "All services stopped."
}

case "$1" in
    start)
        start
        ;;
    stop)
        stop
        ;;
    restart)
        stop
        sleep 1
        start
        ;;
    *)
        echo "Usage: $0 {start|stop|restart}"
        exit 1
        ;;
esac