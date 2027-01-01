#!/bin/zsh
# After-close data routine (READ-ONLY on the account: no orders, no algo starts).
# Run once per trading day after the close (16:05+, or 13:05+ on an early close). Usage: scripts/after_close.sh [YYYY-MM-DD]
# What it saves (and why it can't wait): 1) today's fills via the scorecard (IB keeps TODAY's executions only);
# 2) ORB's reconcile row; 3) ttr_dyn 1-min + BID_ASK bars of every name top_trade_rate ranked today (T15, #75 judge set);
# 3a) top_trade_rate's reconcile row on its recorded books; 4) the recorded scans' bars (#82 / orb_scan / gap tests);
# 6a) gap_continuation's reconcile row on them.
# 3-4 can be re-fetched later; 1 cannot.
# Runs once per day: exits if <day>/DONE.txt exists (FORCE=1 overrides). Test switches: SKIP_RECONCILE=1 (don't add a tally row), SKIP_FETCH=1.
# Output goes to backend/backtest/results/after_close/<day>/ (git-ignored). Never writes backend/algo/logs (only reads the rank file).
set -u
DAY=${1:-$(TZ=America/New_York date +%F)}
ROOT=$(cd "$(dirname "$0")/.." && pwd)
B=$ROOT/backend
PY=$ROOT/.venv/bin/python
OUT=$B/backtest/results/after_close/$DAY
mkdir -p $OUT
[ -e $OUT/DONE.txt ] && [ "${FORCE:-0}" != 1 ] && { echo "$DAY already done (FORCE=1 to rerun; reconcile adds a tally row each run)"; exit 0; }
export PYTHONDONTWRITEBYTECODE=1
cd $B
H=$(curl -s localhost:8000/health)
echo "$H" | grep -q '"mode":"paper_trading"' && echo "$H" | grep -q '"DU' || { echo "health not paper/DU: $H" > $OUT/ABORT.txt; exit 1; }

if [ "$DAY" = "$(TZ=America/New_York date +%F)" ]; then
  $PY -m backtest scorecard --json $OUT/scorecard.json > $OUT/scorecard.txt 2>&1
else
  $PY -m backtest scorecard --date $DAY --json $OUT/scorecard.json > $OUT/scorecard.txt 2>&1
fi
[ "${SKIP_RECONCILE:-0}" = 1 ] || $PY -m backtest reconcile orb --date $DAY --data backtest/data/orbtoday --fetch \
  --executions backtest/data/executions/$DAY.json --executions-dir backtest/data/executions > $OUT/reconcile_orb.txt 2>&1

$PY - "$DAY" > $OUT/ttr_names.txt <<'E'
import csv, sys
from datetime import datetime
from zoneinfo import ZoneInfo
ny = ZoneInfo("America/New_York")
s = sorted({r["symbol"] for r in csv.DictReader(open("algo/logs/top_trade_rate_rank.csv"))
            if datetime.fromisoformat(r["time"]).astimezone(ny).strftime("%F") == sys.argv[1]})
print(",".join(s))
E
if [ -s $OUT/ttr_names.txt ] && [ "${SKIP_FETCH:-0}" != 1 ]; then
  # SPY too: the R5 / R5b filters read its 15-min move (r456_judge.py.txt)
  $PY -m backtest fetch --symbols "$(cat $OUT/ttr_names.txt),SPY" --days 5 --daily "2 M" --ext --quotes --data backtest/data/ttr_dyn > $OUT/fetch_ttr_dyn.txt 2>&1
fi
# 3a) top_trade_rate's reconcile row: today's sim vs real fills on the books it read itself (book_ttr, served where fresh,
# else the synthetic book) and the recorded scans; needs the ttr_dyn bars above and the fills the scorecard saved in 1)
# (from the backend, a past day would have none: IB keeps today's). A tally row per day (sim - real by day).
[ "${SKIP_RECONCILE:-0}" = 1 ] || $PY -m backtest reconcile top_trade_rate --date $DAY --data backtest/data/ttr_dyn \
  --scans-dir backtest/data/scans --books-dir backtest/data/book_ttr --executions backtest/data/executions/$DAY.json \
  --executions-dir backtest/data/executions > $OUT/reconcile_ttr.txt 2>&1
# 5) 5-second bars of every top_trade_rate trade window (exit replays / X5 S5 judge; PR #144). ~11 s per request.
[ "${SKIP_FETCH:-0}" = 1 ] || $PY -m backtest exits fetch --days $DAY > $OUT/fetch_exits_5s.txt 2>&1
# 5a) 5-second BID_ASK bars around every other saved order of the day (after 5: ttr's windows are read from ttr_5s, not
# fetched twice; ~50 requests, ~9 min), then the day's markouts (where the mid went 5 s .. 15 min after each fill; PR #364).
[ "${SKIP_FETCH:-0}" = 1 ] || $PY -m backtest markout fetch --days $DAY > $OUT/fetch_markout_5s.txt 2>&1
$PY -m backtest markout --days $DAY > $OUT/markout.txt 2>&1
# 6) bars of every name the Book Recorder saved today into l2calib (L2 simulator fit / judge: 11-25 + 11-27 + 11-30).
if [ -d backtest/data/book/$DAY ] && [ "${SKIP_FETCH:-0}" != 1 ]; then
  BOOKNAMES=$(ls backtest/data/book/$DAY | sed -n 's/\.csv$//p' | paste -sd, -)
  [ -n "$BOOKNAMES" ] && $PY -m backtest fetch --data backtest/data/l2calib --symbols "$BOOKNAMES" --days 1 --quotes > $OUT/fetch_l2calib.txt 2>&1
fi
[ "${SKIP_FETCH:-0}" = 1 ] || $PY -m backtest fetch --scans $DAY --update --ext --quotes --daily "1 Y" --data backtest/data/scans_bars > $OUT/fetch_scans.txt 2>&1
# 6a) gap_continuation's reconcile row: today's sim vs real fills on the recorded scans' bars above (its pinned universe
# is the recorded gap scans, GAP_UNIVERSE_SCANS; the daily bars give the previous close). Its expectation check and a tally
# row per day, as ORB's and ttr's: tells the market from the simulator or a bug when it leaves its band (12-07)
[ "${SKIP_RECONCILE:-0}" = 1 ] || $PY -m backtest reconcile gap_continuation --date $DAY --data backtest/data/scans_bars \
  --scans-dir backtest/data/scans --executions backtest/data/executions/$DAY.json \
  --executions-dir backtest/data/executions > $OUT/reconcile_gap.txt 2>&1
# 7) the scorecard vs each algo's own logged exit P&L (catches mis-paired fills or mis-booked exits; CHECK lines need a look)
[ -s $OUT/scorecard.json ] && $PY $ROOT/scripts/pnl_check.py $DAY $OUT/scorecard.json algo/logs > $OUT/pnl_check.txt 2>&1
# 7a) each trading algo's day from its run logs (orders, fills, skips with their top reasons, errors); IDLE = no fill in
# 3 / 10 / 20 / 45 / 65 trading days by horizon, with what it was waiting for (option_regime skipped QQQ 11-27..30 unnoticed)
$PY $ROOT/scripts/algo_activity.py $DAY algo/logs > $OUT/activity.txt 2>&1
# 7a2) every closed trade and passed-over signal with what the stock did around it, and the last 20 days' summary
# (leads to test, not findings; reads the run logs and saved fills, asks the backend for bars)
$PY $ROOT/scripts/trade_review.py $DAY > $OUT/review.txt 2>&1 || echo "trade review failed (exit $?)" >> $OUT/review.txt

# 7b) data quality of today's tick recording (order, crossed quotes, regular-session coverage, gaps) while a recorder
# problem can still be fixed before the next open; tick judges leave out a day with a FAIL. Seconds per symbol-day.
# A FAIL never stops the routine: tickcheck.txt ends with the exit status, and a FAIL also leaves TICKCHECK_FAIL.txt
if [ -d backtest/data/ticks/$DAY ]; then
  $PY -m backtest tickcheck $DAY > $OUT/tickcheck.txt 2>&1
  TC=$?
  echo "exit $TC" >> $OUT/tickcheck.txt
  [ $TC = 0 ] || cp $OUT/tickcheck.txt $OUT/TICKCHECK_FAIL.txt
fi
# 7c) the day's saved fills: charged commissions vs the fee model on both plans (by liquidity, price, session, owner),
# and execution quality vs each order's arrival quote (bp / half-spreads / $ by owner, liquidity, session). Read-only
# on the saved executions; no IB request. A day without fills just says so
$PY -m backtest fees $DAY --plan fixed > $OUT/fees.txt 2>&1
$PY -m backtest fees $DAY --plan tiered >> $OUT/fees.txt 2>&1
$PY -m backtest execq $DAY > $OUT/execq.txt 2>&1
# 8) convert the finished days of tick recordings (a SPY+QQQ day is a few hundred MB of text): Parquet when pyarrow is installed (requirements-research.txt), else gzip; read() opens any form.
# Normally tick_close.sh did it after midnight; a day it missed is converted here, with the same gzip -6 size report (PR #195 rule)
$PY -c "from backtest.recordings import ticks; s = []; n = ticks.compress(sizes=s); print(n, 'tick files compressed'); print(ticks.size_report(s))" > $OUT/ticks_gzip.txt 2>&1
# 8a) company figures (revenue, profit, shares ...) from the SEC, whose file is rebuilt every night: ~2 minutes when it changed,
# seconds when not. No IB. A failure keeps the table as it was and only shows in fundamentals.txt
[ "${SKIP_FETCH:-0}" = 1 ] || $PY -m backtest fundamentals > $OUT/fundamentals.txt 2>&1
# 8b) FINRA's short interest (twice a month; seconds when nothing is new) and tonight's earnings calendar from IB's scanner
# (~10 minutes at most; IB keeps no history of it, so a missed day stays missing)
[ "${SKIP_FETCH:-0}" = 1 ] || $PY -m backtest short-interest > $OUT/short_interest.txt 2>&1
[ "${SKIP_FETCH:-0}" = 1 ] || $PY -m backtest earnings > $OUT/earnings.txt 2>&1
echo "done $(date)" > $OUT/DONE.txt
# 9) off-site copy to S3 of everything backed up (recordings, sensitive, market, derived, memory), finished days only; after DONE so a slow upload never holds the data steps (skipped until TICK_S3_BUCKET / AWS_PROFILE / AWS_REGION are in .env); never deletes
$PY -m backtest data --sync > $OUT/s3_sync.txt 2>&1
