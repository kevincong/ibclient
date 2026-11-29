#!/bin/zsh
# Close the finished tick days: convert them (Parquet when pyarrow is installed, else gzip), then copy
# everything backed up to S3. READ-ONLY on the account (no orders, no backend calls).
# A tick day is closed once its New York date is over and its files were idle for 5 minutes (backtest/ticks.py
# is_closed), so run it after midnight New York, e.g. 00:30, once a day. Idempotent: a closed day is converted
# once and uploaded once (a failed upload is retried next run). Output: backend/backtest/results/after_close/<today>/.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
B=$ROOT/backend
PY=$ROOT/.venv/bin/python
OUT=$B/backtest/results/after_close/$(TZ=America/New_York date +%F)
mkdir -p $OUT
export PYTHONDONTWRITEBYTECODE=1
cd $B
$PY -c "from backtest import ticks; print(ticks.compress(), 'tick files converted')" >> $OUT/ticks_close.txt 2>&1
$PY -m backtest data --sync >> $OUT/ticks_close.txt 2>&1
