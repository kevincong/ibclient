#!/bin/zsh
# Close the finished tick days: convert them (Parquet when pyarrow is installed, else gzip), convert the other
# finished data CSVs to Parquet (`backtest data --parquet`: the recorders' finished days), then copy everything backed
# up to S3. READ-ONLY on the account (no orders, no backend calls).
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
# the gzip -6 size of each CSV is measured before it is converted (PR #195 rule: Parquet only if >= 25% smaller)
$PY -c "from backtest import ticks; s = []; n = ticks.compress(sizes=s); print(n, 'tick files converted'); print(ticks.size_report(s))" >> $OUT/ticks_close.txt 2>&1
# the whole day just closed, after-hours included: after_close.sh's tickcheck (16:37) sees the after-hours
# session only up to its own run (ext_max_silence_s: what the Tick Recorder's staleness alert sees)
PREV=$(TZ=America/New_York date -v-1d +%F)
if [ -d backtest/data/ticks/$PREV ]; then
  FULL=$B/backtest/results/after_close/$PREV
  mkdir -p $FULL
  $PY -m backtest tickcheck $PREV > $FULL/tickcheck_full.txt 2>&1
  echo "exit $?" >> $FULL/tickcheck_full.txt
fi
# the recorders' finished days (book, quotes, scans, sysmem ...) become Parquet BEFORE the upload, so S3 gets them as
# Parquet; each CSV is removed only once its Parquet reads back the same (files that aren't tables stay CSV)
$PY -m backtest data --parquet >> $OUT/ticks_close.txt 2>&1
echo "data --parquet exit $?" >> $OUT/ticks_close.txt
$PY -m backtest data --sync >> $OUT/ticks_close.txt 2>&1
