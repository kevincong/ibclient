#!/bin/bash
# Rotate the dev-server logs in logs/ (backend.log, frontend.log, the *.prev.log copies start.sh keeps):
# a log over MAX_MB is gzipped to logs/<name>.<time>.gz and emptied in place (the servers append, so they
# keep writing to the same file), and only the newest KEEP archives per log are kept.
#
# Usage: scripts/rotate_logs.sh [--dry-run]       env: MAX_MB (default 50), KEEP (default 5)
# Not touched: backend/algo/logs (the algos' own logs, ledgers and journals: research and the tests never write there).
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
LOGS=${LOG_DIR:-$ROOT/logs}
MAX=$(( ${MAX_MB:-50} * 1024 * 1024 )); KEEP=${KEEP:-5}; DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1
[ -d "$LOGS" ] || { echo "no $LOGS"; exit 0; }
for f in "$LOGS"/*.log; do
  [ -f "$f" ] || continue
  size=$(wc -c < "$f" | tr -d ' ')
  [ "$size" -gt "$MAX" ] || continue
  arch="$f.$(date +%Y%m%d-%H%M%S).gz"
  echo "rotate $(basename "$f") ($((size / 1048576)) MB) -> $(basename "$arch")"
  [ "$DRY" = 1 ] && continue
  gzip -c "$f" > "$arch" && : > "$f"
done
for f in "$LOGS"/*.log; do
  [ -f "$f" ] || continue
  ls -1t "$f".*.gz 2>/dev/null | tail -n +$((KEEP + 1)) | while read -r old; do
    echo "remove old archive $(basename "$old")"
    [ "$DRY" = 1 ] || rm -f "$old"
  done
done
