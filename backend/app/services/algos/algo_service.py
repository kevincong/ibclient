"""Read-only view of the standalone trading algos for the dashboard.

The algos run as separate processes and talk to this backend over HTTP, so
the backend has no in-memory state about them. What it can see is on disk:
each run writes ``backend/algo/logs/<key>_<YYYYmmdd_HHMMSS>.log`` and a
``<key>.pid`` marker (see ``algo/utils/run_logger.py``). From those this service
reports whether each algo is running, and summarizes its latest run by
classifying log lines into events (orders, fills, exits, risk, errors).

It can also start and stop them. A started algo is a detached child process
(its own session, so backend reloads don't take it down) whose console
output goes to ``logs/<key>.console.log``. Stopping sends a signal the
algo's shared runner understands (see ``utils.runtime.run_algo``): SIGINT to
stop — positions keep their broker stops — or SIGUSR1 to close the algo's
own positions first.
"""

import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from collections import deque
from datetime import datetime, timedelta

from app.core import code_age, paths
from app.core.errors import BadRequestError, NotFoundError, PaperOnlyError
from app.core.ib.ib_connection import ib_connection
from app.core.market_calendar import NY, now_ny
from app.core.market_calendar import session as market_session
from app.core.orders.order_tags import algo_ref, paper_only

logger = logging.getLogger(__name__)

ALGO_DIR = str(paths.ALGO)
LOG_DIR = str(paths.ALGO_LOGS)
REPO_ROOT = str(paths.REPO)
DATA_DIR = str(paths.DATA)  # the recorders' output

START_CHECK_SECONDS = 1.5  # an import/config error kills the process this fast
STOP_WAIT_SECONDS = 8.0  # plain stop: wait this long for a clean exit

# Lifecycle stage of each algo, from the research process (idea -> backtest ->
# paper -> running -> retired; "tool" for non-trading helpers), with the
# one-line evidence behind it. The dashboard shows both and warns before
# starting an algo that isn't paper/running. Update them when the evidence does.
STAGES = ("idea", "backtest", "paper", "running", "retired", "tool")

# The ORB paper forward test's universe (expectation band in the research
# register): pinned so a Start or restart from the dashboard runs the same
# test, not the script's six defaults.
# Nine of the twenty it ran until 2026-12-28: the other eleven went to low_close_rebound.
ORB_FORWARD_TEST_SYMBOLS = "TSLA,META,QQQ,SPY,AVGO,NFLX,CRM,ADBE,IWM"

# What news_sentiment watches beside its first eight (2026-12-29): 140 of the 150 liquid US common stocks that gapped
# most often 2024-07..2025-06, i.e. those news moves; the ones another algo holds alone are left out.
NEWS_UNIVERSE = (
    "RGTI,QUBT,BBAI,NNE,OKLO,SMCI,QBTS,HIMS,SMR,IONQ,ACHR,IREN,SOUN,APLD,LUNR,HUT,TEM,"
    "CLSK,DJT,CRDO,HOOD,UPST,RIOT,CORZ,ALAB,ZETA,MBLY,CLS,AUR,AFRM,VRT,RDDT,MSTR,APP,"
    "RKLB,PLTR,BE,ASTS,MARA,RUN,COHR,W,RXRX,MRVL,JOBY,ANET,LITE,FN,CDE,VST,VKTX,TLN,"
    "NET,CVNA,VFC,SOFI,FTAI,ELF,DELL,COIN,CLF,AI,U,SG,RH,PTON,PINS,P,ONTO,GEV,FIVE,"
    "XPO,SHOP,NXT,ENPH,CIEN,CEG,SNOW,SN,S,NCLH,MDB,FOUR,ANF,WDC,UAL,TPR,TMDX,NVT,MPWR,"
    "LSCC,KSS,GTLB,FSLR,FIX,DOCS,CRS,CE,APO,AEO,AA,TWLO,TER,TEAM,RIVN,RBRK,LYFT,IBKR,"
    "HUM,HPE,HL,GAP,FLUT,FLEX,ESTC,ENTG,DUOL,CRWD,CROX,CELH,CCL,AAL,WSM,TOST,SHAK,SAIA,"
    "PTEN,MRNA,LCID,KLAC,KKR,IOT,HUBS,ETN,EME,EAT,DOCU,CNC,CG,CAVA"
)
# Every algo runs on the one paper account at once (user's decision 2026-11-24)
# and IB nets an account's shares by symbol: two algos on opposite sides of one
# symbol would cancel out, shrink each other's ledger and leave stops behind
# with nothing to protect. So each algo is pinned to symbols no other uses, and
# the scanner-driven ones (top trade rate, gap continuation) exclude them all.
# pairs_stat_arb's residual book (stocks vs their sector ETF): sector ETF: stocks.
# Same as the algo's default; every name here is free of the other paper algos.
PAIR_RESIDUAL_UNIVERSE = (
    "XLF:BAC|WFC|C|GS|MS|AXP|USB|PNC|SCHW,"
    "XLE:CVX|COP|SLB|EOG|OXY|HAL|VLO|APA|DVN,"
    "XLV:JNJ|MRK|ABT|AMGN|GILD|BMY|MDT,"
    "XLY:LOW|MCD|NKE|SBUX|TGT|F|EBAY|BKNG,"
    "XLP:PG|KO|PEP|MO|CL|KMB|GIS|SYY,"
    "XLU:DUK|SO|NEE|D|AEP|EXC|SRE|XEL|ED|PEG,"
    "XLB:LIN|DD|NEM|FCX|NUE|APD|ECL|IP|VMC|MLM"
)
PAPER_SYMBOLS = {
    "orb": ORB_FORWARD_TEST_SYMBOLS,
    "vwap_reversion": "IVV,DIA,QQQM",  # QQQM since 2026-12-27; QQQ is ORB's
    # SOXX, not XLF: ofi holds ~1 min, and on XLF the median 1-min mid move (2.7 bp) is below one
    # round trip's cost (1.8 bp spread + ~4 bp fees at $5k), so even a perfect call loses; SOXX moves
    # 9.6 bp a minute for 5.5 bp of cost (5 RTH days of BID_ASK bars, 2026-11-26). SPY / QQQ / IWM are ORB's.
    "order_flow_imbalance": "SOXX",
    "news_sentiment": "JPM,LLY,UNH,WMT,XOM,COST,HD,PFE",
    "soxl_soxs": "SOXL,SOXS",  # fixed in the algo
    "etf_dual_momentum": "SCHX,EFA,IEF",  # IEF: its defensive leg
    # 34 ETFs since 2026-12-25 (the first six before): at least $20M a day, a spread of at most 5 bp,
    # moves of 0.3% a day or more, no two that move alike (> 0.97), none of another algo's.
    "rsi_pullback": "VTI,IJR,XLI,VEA,EWJ,EWG,DBA,EWL,EZU,FDN,FXI,IAU,IGV,IHF,IHI,IJH,"
    "ILF,ITA,IWD,IWF,IWN,IWO,IYH,KIE,RSP,SDY,TLH,USO,VDE,VFH,VGT,VIG,VOX,VPL",
    # 25 of the 61 large stocks its rule was tested on: those no other algo held, and eleven of ORB's
    "low_close_rebound": "AAPL,AMAT,AMD,AMZN,BA,CAT,CSCO,DE,DIS,FDX,GE,GOOGL,HON,IBM,INTC,MSFT,MU,"
    "NVDA,ORCL,QCOM,T,TXN,UNP,UPS,VZ",
    "month_end_treasury": "VGIT",  # not IEF: dual momentum's defensive leg
    # its ETF pairs, then the residual book: 7 sector ETFs and their stocks
    # (pairs_stat_arb_algo.RES_DEFAULT_UNIVERSE, pinned in its run_env)
    "pairs_stat_arb": "XLK,VUG,EWA,EWC,"
    + ",".join(
        sorted(
            {
                x
                for part in PAIR_RESIDUAL_UNIVERSE.split(",")
                for x in part.replace(":", "|").split("|")
            }
        )
    ),
}
PAPER_EXCLUDE = ",".join(PAPER_SYMBOLS.values())
# Watched beside an algo's own stocks and NOT kept from the scanner algos: first come, first served. That is safe
# only because news, top trade rate and gap continuation each pass over a stock the account already holds.
SHARED_SYMBOLS = {"news_sentiment": NEWS_UNIVERSE}

ALGOS: list[dict] = [
    {
        "key": "top_trade_rate",
        "stage": "paper",
        "verdict": "New rule on paper from 2026-12-31 without a backtest; the order-book rule before it lost.",
        "title": "Top Trade Rate",
        "script": "top_trade_rate_algo.py",
        "style": "Pullback",
        "summary": "From the most active stocks with good company figures, buys a pullback to "
        "VWAP that turns up, with a stop one daily range away that becomes a trail. Untested "
        "(TTR_RULE=book = the order-book rule).",
        "sessions": ["RTH"],  # default; choose per run (session_env)
        "configurable_sessions": ["RTH"],  # the pullback rule trades no other
        "session_env": "TTR_SESSIONS",
        "horizon": "Intraday",
        "run_env": {
            "TTR_RULE": "pullback",  # at the user's request, 2026-12-31
            "TTR_EXCLUDE": PAPER_EXCLUDE,
            # the three below are read by the order-book rule only (TTR_RULE=book)
            "TTR_DEPTH_LINES": "1",
            "TTR_RECORD_BOOKS": "1",  # the books it really traded on
            # ST10 (the script's default too; passed its forward judge 12-08): close
            # a short that hasn't reached the break-even arm within 10 min.
            "TTR_SHORT_TIME_STOP": "600",
        },
    },
    {
        "key": "orb",
        "stage": "paper",
        "verdict": "Paper forward test kept only to compare real fills with the simulator; it lost in every backtest period.",
        "title": "Opening Range Breakout",
        "script": "opening_range_breakout_algo.py",
        "style": "Breakout",
        "summary": "Buys volume-confirmed breaks of the 9:30-9:45 range on liquid "
        "high-beta names; breakeven at +1R, trails at +2R.",
        "sessions": ["RTH"],
        "horizon": "Intraday",
        # Env vars every start from here sets (over the backend's own), so a
        # forward test's configuration survives restarts.
        "run_env": {"ORB_SYMBOLS": ORB_FORWARD_TEST_SYMBOLS},
    },
    {
        "key": "vwap_reversion",
        "stage": "paper",
        "verdict": "Beat the dip-buying rule it replaced on unseen days (2022-24), but only about "
        "breaks even after costs on the ETFs it trades; QQQM on trial.",
        "title": "VWAP Breakout",
        "script": "vwap_reversion_algo.py",
        "style": "Breakout",
        "summary": "Goes with the move, long or short, once an index ETF has left its usual "
        "range for the time of day; the stop follows VWAP, flat before the close.",
        "sessions": ["RTH"],
        "horizon": "Intraday",
        "run_env": {"VWAP_SYMBOLS": PAPER_SYMBOLS["vwap_reversion"]},
    },
    {
        "key": "gap_continuation",
        "stage": "paper",
        "verdict": "Its longs lost in every test; its shorts broke even over 2022-26.",
        "title": "Gap Continuation",
        "script": "gap_continuation_algo.py",
        "style": "Momentum",
        "summary": "At 10:00 sells the 5 biggest gap-downs short, a fixed notional each "
        "with a disaster stop 3 daily ranges away; out in the closing auction.",
        "sessions": ["RTH"],
        "horizon": "Intraday",
        "run_env": {
            "GAP_EXCLUDE": PAPER_EXCLUDE,
            # Shorts only, with the wider stop: better than both sides with a 1-ATR stop in each year
            # 2022-26 (1,218 days of 1-minute bars). Only the gap-down list is needed then.
            "GAP_LONGS": "0",
            "GAP_STOP_ATR": "3",
            "GAP_UNIVERSE_SCANS": "LOW_OPEN_GAP",
            # exit in the closing auction (2026-12-12): nets more than the 15:55 close in the
            # backtest on the recorded scan days 11-25..12-11 (+$0.075 a trade at Tiered)
            "GAP_EXIT_MOC": "1",
        },
    },
    {
        "key": "order_flow_imbalance",
        "stage": "paper",
        "verdict": "Replaced the order book scalper (about -$26 a day on paper); +$2 a day in the "
        "backtest on 2024-26, but its last year lost and it failed one of five conditions.",
        "title": "Order Flow (Turn Day)",
        "script": "order_flow_imbalance_algo.py",
        "style": "Momentum",
        "summary": "When SOXX makes a large move against yesterday's direction, goes with it "
        "after a short pause, long or short; stop at yesterday's close, flat before the close.",
        "sessions": ["RTH"],
        "horizon": "Intraday",
        "run_env": {
            "OFI_SYMBOLS": PAPER_SYMBOLS["order_flow_imbalance"],
            "OFI_RECORD_BOOKS": "1",  # only its old rule (OFI_RULE=book) reads books
        },
    },
    {
        "key": "news_sentiment",
        "stage": "paper",
        "verdict": "No edge: the three-day rule lost $2,438 on 261 trades over an unseen year (2025-07..2026-07, "
        "150 stocks, results filings). On paper to improve on.",
        "title": "News Sentiment",
        "script": "news_sentiment_algo.py",
        "style": "Event-driven",
        "summary": "Buys 15 min after results or guidance that the stock answers with a rise (any company's "
        "results filing, headlines of the watched names); 10% broker stop, sold the third session.",
        "sessions": ["RTH", "EXT", "OVERNIGHT"],
        "horizon": "Multi-day",
        "run_env": {
            "NEWS_RULE": "drift",
            "NEWS_EXCLUDE": ",".join(v for k, v in PAPER_SYMBOLS.items() if k != "news_sentiment"),
            "NEWS_SYMBOLS": PAPER_SYMBOLS["news_sentiment"]
            + ","
            + SHARED_SYMBOLS["news_sentiment"],
            "NEWS_FINBERT": "1",  # FinBERT's score in the log
            "NEWS_REQUIRE_FINBERT": "1",  # and a buy only when it agrees with the word list
            "NEWS_SECOND_LOOK": "1",  # or Claude says buy; paper only, $0.25 a day
            "NEWS_SESSIONS": "RTH",
        },
    },
    {
        "key": "soxl_soxs",
        "stage": "paper",
        "verdict": "Made money in each year of 2019-24, unseen before; lost in autumn 2026.",
        "title": "SOXL After a Fall",
        "script": "soxl_soxs_momentum_algo.py",
        "style": "Mean reversion",
        "summary": "Buys SOXL at 10:00 the day after QQQ fell more than 0.6%, if SOXL is above its open, "
        "and sells at the next open. Holds a 3x fund overnight; about 30 trades a year.",
        "sessions": ["RTH", "EXT", "OVERNIGHT"],
        "horizon": "Overnight",
        # Resting stop-limit at IB, 04:00-20:00, 2% beyond the algo's own 8% stop: covers an algo / backend outage.
        "run_env": {"SOXL_DISASTER_STOP_PCT": "0.10"},
    },
    {
        "key": "etf_dual_momentum",
        "stage": "paper",
        "verdict": "2017-26 replay: +79% vs +186% for holding SPY, with a lower Sharpe.",
        "title": "ETF Dual Momentum",
        "script": "etf_dual_momentum_algo.py",
        "style": "Trend following",
        "summary": "Holds the strongest risk ETF while it beats T-bills, else "
        "rotates to bonds. Decided daily near the close.",
        "sessions": ["RTH"],
        "horizon": "Multi-month",
        "run_env": {
            "DM_RISK_SYMBOLS": "SCHX,EFA",
            "DM_DEFENSIVE_SYMBOL": "IEF",
            # best tested so far (#83): 2 / 6 / 12-month mean score, 1% margin
            "DM_LOOKBACKS": "42,126,252",
            "DM_MARGIN": "0.01",
        },
    },
    {
        "key": "rsi_pullback",
        "stage": "paper",
        "verdict": "A small gain over the market's drift in 17 years of daily prices, not proven.",
        "title": "RSI(2) Pullback",
        "script": "rsi_pullback_algo.py",
        "style": "Mean reversion",
        "summary": "Buys sharp 2-day dips (RSI2 < 10) in index ETFs above their "
        "200-day average near the close, at most 10 at once; sells into the bounce.",
        "sessions": ["RTH"],
        "horizon": "Multi-day",
        "run_env": {"RSI_SYMBOLS": PAPER_SYMBOLS["rsi_pullback"], "RSI_MAX_POSITIONS": "10"},
    },
    {
        "key": "low_close_rebound",
        "stage": "paper",
        "verdict": "Made money in each year of 2022-26, unseen before; a t of 2, and never on paper yet.",
        "title": "Low-Close Rebound",
        "script": "low_close_rebound_algo.py",
        "style": "Mean reversion",
        "summary": "After a day SPY closed in the low quarter of its range with VIX at 20 or more, buys the 5 "
        "large stocks that move most with the market at 10:00 and sells at the next open. About 27 such days a year.",
        "sessions": ["RTH"],
        "horizon": "Overnight",
        "run_env": {
            "LCR_SYMBOLS": PAPER_SYMBOLS["low_close_rebound"],
            "LCR_PLACES": "5",
            "LCR_NOTIONAL": "2000",
        },
    },
    {
        "key": "month_end_treasury",
        "stage": "paper",
        "verdict": "+0.13% a month after fees on 2019-26 daily closes (seen data); the idea's own test, "
        "on IEF, narrowly missed significance. On paper to collect new months.",
        "title": "Month-End Treasury",
        "script": "month_end_treasury_algo.py",
        "style": "Calendar",
        "summary": "Holds an intermediate Treasury ETF over the last three trading days of each "
        "month, in and out through the closing auction.",
        "sessions": ["RTH"],
        "horizon": "Multi-month",  # one trade a month
        "run_env": {
            "METR_SYMBOL": PAPER_SYMBOLS["month_end_treasury"],
            "METR_NOTIONAL": "9000",
        },
    },
    {
        "key": "pairs_stat_arb",
        "stage": "paper",
        "verdict": "Stock pairs lost while they opened every day; opening only after a VIX of 20 they gained a little on 2017-26 prices, not proven. ETF pairs made about nothing: switched off.",
        "title": "Pairs Stat Arb",
        "script": "pairs_stat_arb_algo.py",
        "style": "Market neutral",
        "summary": "Trades large stocks that have strayed from their sector's ETF (Avellaneda-Lee s-score), "
        "decided daily near the close, hedged by beta; opens only when VIX closed at 20 or more "
        "the day before. Its ETF pairs are off: one still held is managed to its exit.",
        "sessions": ["RTH"],
        "horizon": "Multi-day",
        "run_env": {
            "PAIR_SYMBOLS": "XLK:VUG,EWA:EWC",
            "PAIR_ETF": "0",  # no new ETF pair (R119); a held one is managed to its exit
            "PAIR_RESIDUAL_UNIVERSE": PAIR_RESIDUAL_UNIVERSE,
        },
    },
    {
        "key": "agent_desk",
        "stage": "idea",
        "verdict": "Not tested yet. Claude makes the decisions; code keeps the limits. Paper accounts only.",
        "title": "Agent Desk",
        "script": "agent_desk_algo.py",
        "style": "Agent",
        "summary": "Claude studies news about a stock, decides whether to trade it for 1 to 10 trading "
        "days, and looks after the position.",
        # Shown before a start: no other algo costs money to run.
        "costs": "up to $1 a day for Claude (AGENT_DAILY_USD in .env)",
        "sessions": ["RTH"],
        "horizon": "Multi-day",
        "run_env": {"AGENT_EXCLUDE": PAPER_EXCLUDE},
    },
    {
        "key": "agent_releases",
        "stage": "paper",
        "verdict": "Test: does reading a results release tell where the stock goes? Paper accounts only.",
        "title": "Release Reader",
        "script": "release_reader_algo.py",
        "style": "Agent",
        "summary": "Claude reads results releases whose stocks jumped, before the open, at it or after the close, "
        "and trades the side it takes until the next close.",
        "costs": "up to $1 a day for Claude (AGENT_DAILY_USD in .env), 5 to 8 cents a release",
        "sessions": ["RTH", "EXT"],
        "horizon": "Overnight",
        "run_env": {"AGENT_EXCLUDE": PAPER_EXCLUDE},
    },
    {
        "key": "futures_trend",
        "stage": "backtest",
        "verdict": "Failed its test (2011-26: +0.4% a year, t 0.6, needed 2.1). Shadow only: places no orders.",
        "title": "Futures Trend (shadow)",
        "script": "futures_trend_algo.py",
        "style": "Trend",
        "summary": "After CME's close, works out what daily long/short trend on eight micro futures would "
        "hold and logs it with its P&L since 2026-12-28. No orders.",
        "costs": "nothing: no orders",
        "sessions": ["RTH"],
        "horizon": "Weeks",
        "orders": False,  # sends none: never "idle" for having no fills, and Start says so
    },
    {
        "key": "option_regime",
        "stage": "paper",
        "verdict": "Loses after costs on modelled option prices, 2009-26: about $6 a trade as set "
        "now, $18 with every structure on. No edge found.",
        "title": "Option Regime",
        "script": "option_regime_algo.py",
        "style": "Options",
        "summary": "Buys a call spread on an ETF in an uptrend, sized by max loss; exits at 50% of "
        "max profit, a 50% stop, before expiry week or on a regime flip. Its other option "
        "structures are off.",
        "sessions": ["RTH"],
        "horizon": "Multi-week",
    },
    {
        "key": "book_recorder",
        "stage": "tool",
        "verdict": "Research tool: records order books, places no orders.",
        "title": "Book Recorder",
        "script": "tools/book_recorder.py",
        "style": "Research",
        "summary": "Places no orders. Saves the live Level 2 book of the top-trade-rate "
        "names once a second, before the open too (07:00-09:28), to measure whether book "
        "imbalance predicts the next move (python -m backtest edge). Uses the 3 depth lines: stop the order-book algos "
        "while it records.",
        "sessions": ["RTH"],
        "horizon": "Data",
        "trades": False,
        # Folders by NY date under backtest/data/<dir>; quiet longer than
        # stale_seconds inside these sessions means data is being lost.
        "records": {"dir": "book", "sessions": ["RTH"], "stale_seconds": 300},
        # 1 of the 3 depth lines; top trade rate has another
        "run_env": {"REC_DEPTH_LINES": "1"},
    },
    {
        "key": "quote_recorder",
        "stage": "tool",
        "verdict": "Research tool: records quotes around the clock, places no orders.",
        "title": "Quote Recorder",
        "script": "tools/quote_recorder.py",
        "style": "Research",
        "summary": "Places no orders. Saves the bid/ask of SOXL, SOXS, SPY, QQQ, TSLA and "
        "NVDA every 5 s in every session, to check the simulator's spreads outside regular "
        "hours (python -m backtest spreads). Holds 6 quote lines.",
        "sessions": ["RTH", "EXT", "OVERNIGHT"],
        "horizon": "Data",
        "trades": False,
        # A row every 5 s per symbol, even without a quote.
        "records": {"dir": "quotes", "sessions": ["RTH", "EXT", "OVERNIGHT"], "stale_seconds": 300},
    },
    {
        "key": "tick_recorder",
        "stage": "tool",
        "verdict": "Research tool: records every quote change and trade, places no orders.",
        "title": "Tick Recorder",
        "script": "tools/tick_recorder.py",
        "style": "Research",
        "summary": "Places no orders. Saves every quote change and every print of SPY and QQQ "
        "(IB's tick-by-tick stream), so lead-lag between names and a passive order's queue "
        "position can be tested at tick resolution. Uses 4 of IB's 5 tick-by-tick requests.",
        "sessions": ["RTH", "EXT"],
        "horizon": "Data",
        "trades": False,
        # SPY / QQQ quotes change several times a second in RTH and pre-market alike
        # (11-30 04:00-04:31: longest gap between quote rows 3.4 s, between prints 29 s);
        # quiet for 5 min in either session it records = lost data.
        "records": {"dir": "ticks", "sessions": ["RTH", "EXT"], "stale_seconds": 300},
    },
    {
        "key": "scan_recorder",
        "stage": "tool",
        "verdict": "Research tool: records IB scanner results, places no orders.",
        "title": "Scan Recorder",
        "script": "tools/scan_recorder.py",
        "style": "Research",
        "summary": "Places no orders. On trading days saves IB's gap lists, market-wide "
        "stocks in play (09:30-11:30), opening (09:00-09:29) and closing (15:45-16:00) "
        "auction imbalances and halts, so "
        "scanner-picked universes become backtestable (IB keeps no scanner history).",
        "sessions": ["RTH"],
        "horizon": "Data",
        "trades": False,
        # HALTED every 5 min through RTH, so a write at least every 5 min.
        "records": {"dir": "scans", "sessions": ["RTH"], "stale_seconds": 600},
    },
    {
        "key": "memory_recorder",
        "stage": "tool",
        "verdict": "Tool: records which processes hold the machine's memory, places no orders.",
        "title": "Memory Recorder",
        "script": "tools/memory_recorder.py",
        "style": "Monitoring",
        "summary": "Places no orders, needs no IB. Saves free memory, swap and every process "
        "over 300 MB (with who started it) every minute, every 10 s while memory is tight, "
        "so a frozen Mac can be traced to a program (python -m backtest memory DAY). Posts "
        "each day's summary to Discord after midnight and keeps 3 days.",
        "sessions": ["RTH", "EXT", "OVERNIGHT", "CLOSED"],
        "horizon": "Monitoring",
        "trades": False,
        # A sample a minute, around the clock and on weekends. Not backed up: each day is
        # reported to Discord after midnight and deleted 3 days later.
        "records": {
            "dir": "sysmem",
            "sessions": ["RTH", "EXT", "OVERNIGHT", "CLOSED"],
            "stale_seconds": 300,
            "backup": False,
        },
    },
    {
        "key": "discord_notifier",
        "stage": "tool",
        "verdict": "Tool: posts fills, hourly highlights and alerts to Discord, places no orders.",
        "title": "Discord Notifier",
        "script": "tools/discord_notifier.py",
        "style": "Monitoring",
        "summary": "Places no orders. Posts every fill, an hourly highlight (04-20 ET on "
        "trading days) and alerts (disconnects, data not live, missing or doubled stops, an "
        "algo that stopped) to the private Discord server's webhooks in .env.",
        "sessions": ["RTH", "EXT", "OVERNIGHT"],
        "horizon": "Monitoring",
        "trades": False,
    },
]


# Private algos: scripts and a registry.json in backend/algo/private/ (git-ignored,
# never published). registry.json is a list of entries shaped like the ones above; a
# "script" is a file name inside that folder, and a key that already exists is skipped.
PRIVATE_DIR = os.path.join(ALGO_DIR, "private")


def load_private(directory: str = PRIVATE_DIR) -> list[dict]:
    """The private registry's valid entries (an unreadable file or entry is skipped)."""
    path = os.path.join(directory, "registry.json")
    try:
        with open(path) as f:
            entries = json.load(f)
        assert isinstance(entries, list)
    except FileNotFoundError:
        return []
    except OSError, ValueError, AssertionError:
        logger.warning("private/registry.json is unreadable: ignored")
        return []
    found, taken = [], {a["key"] for a in ALGOS}
    for e in entries:
        if not isinstance(e, dict) or not e.get("key") or not e.get("script") or e["key"] in taken:
            continue
        taken.add(e["key"])
        found.append(
            {
                "stage": "idea",
                "verdict": "Private algo.",
                "title": e["key"].replace("_", " ").title(),
                "style": "Private",
                "summary": "",
                "sessions": ["RTH"],
                "horizon": "",
                **e,
                "script": os.path.join("private", e["script"]),
            }
        )
    return found


ALGOS += load_private()
_BY_KEY = {a["key"]: a for a in ALGOS}

# Algos that hold positions without a resting broker stop, by design (daily
# rebalancers, the hedged pairs book, options).
NO_BROKER_STOPS = {
    "futures_trend",
    "low_close_rebound",
    "etf_dual_momentum",
    "rsi_pullback",
    "month_end_treasury",
    "pairs_stat_arb",
    "option_regime",
}
# FIX PEGGED: how IB reports an adjustable stop after its trigger turned it into a trail
# (top trade rate's broker exits; SNDK 2026-11-30 read "NO stop" from then until its exit).
_PROTECTIVE_TYPES = {"STP", "STP LMT", "TRAIL", "TRAIL LIMIT", "FIX PEGGED"}
_DONE = {"Cancelled", "ApiCancelled", "Filled", "Inactive"}


def protection(
    owned: dict[str, float],
    orders: list[dict],
    key: str,
    broker_stops: bool = True,
    pending: frozenset[str] | set[str] = frozenset(),
) -> dict:
    """Per owned symbol: how many of its shares the algo's own (``algo:<key>``)
    working exit-side stops / trails cover. ``status``: ok (covered once), over (more than the position:
    two live stops would over-sell into the other side; seen on ORB's restart
    2026-11-27), under, none (no stop; ``expected`` False for algos without
    broker stops by design), pending (no stop on a ``pending`` symbol: a fill inside the
    fresh-fill window that the account doesn't hold, a position just opened or just
    closed, not yet settled either way; nothing to alert on). ``orders``: dicts with
    symbol, action, orderType, quantity, status, orderRef."""
    out = {}
    for symbol, shares in owned.items():
        if not shares:
            continue
        exit_action = "SELL" if shares > 0 else "BUY"
        mine = [
            o
            for o in orders
            if o.get("symbol") == symbol
            and o.get("orderRef") == algo_ref(key)
            and str(o.get("action", "")).upper() == exit_action
            and str(o.get("orderType", "")).upper() in _PROTECTIVE_TYPES
            and o.get("status") not in _DONE
        ]
        covered = sum(float(o.get("quantity") or 0) for o in mine)
        size = abs(shares)
        status = (
            ("pending" if symbol in pending else "none")
            if not mine
            else "over"
            if covered > size
            else "under"
            if covered < size
            else "ok"
        )
        out[symbol] = {
            "shares": shares,
            "covered": covered,
            "orders": [
                {
                    "orderId": o.get("orderId"),
                    "orderType": o.get("orderType"),
                    "orderRef": o.get("orderRef"),
                }
                for o in mine
            ],
            "status": status,
            "expected": broker_stops,
        }
    return out


# Mirrors algo/utils/ledger.py: a fill this recent may not be in the account's
# positions yet, so a running algo's ledger entry that new is never cut.
OWNED_SETTLE_SECONDS = 60.0


def held_part(owned: dict[str, float], held: dict[str, float]) -> tuple[dict, list[str]]:
    """``owned`` cut to the shares ``held`` still has on the same side (the
    ledger's own shrink rule), and the symbols dropped entirely."""
    out, stale = {}, []
    for symbol, shares in owned.items():
        have = held.get(symbol, 0.0)
        if shares * have > 0:
            out[symbol] = shares if abs(shares) <= abs(have) else have
        else:
            stale.append(symbol)
    return out, stale


def last_write(folder: str) -> float | None:
    """When a recorder last wrote: the newest file time in its latest date
    folder (``<folder>/<YYYY-MM-DD>/``), or None if it has never written."""
    try:
        days = sorted(e.name for e in os.scandir(folder) if e.is_dir())
    except FileNotFoundError:
        return None
    for day in reversed(days):
        times = [e.stat().st_mtime for e in os.scandir(os.path.join(folder, day)) if e.is_file()]
        if times:
            return max(times)
    return None


def recording_status(spec: dict, now: datetime, data_dir: str | None = None) -> dict:
    """Whether a recorder should be writing now and whether it is.

    ``expected``: ``now`` is in one of its sessions and has been for
    ``stale_seconds`` (a grace period after the session opens, before the
    first write). ``stale``: expected, but nothing written for longer than
    ``stale_seconds``. Recordings can't be backfilled, so stale = data lost.
    Reads the default folders only (not a recorder's ``*_DIR`` override)."""
    grace = timedelta(seconds=spec["stale_seconds"])
    expected = (
        market_session(now) in spec["sessions"] and market_session(now - grace) in spec["sessions"]
    )
    last = last_write(os.path.join(data_dir or DATA_DIR, spec["dir"]))
    age = None if last is None else now.timestamp() - last
    return {
        "last_write": None if last is None else datetime.fromtimestamp(last, NY).isoformat(),
        "age_s": None if age is None else round(age),
        "expected": expected,
        "stale": expected and (age is None or age > spec["stale_seconds"]),
    }


# Ordered: the first matching kind wins ("filled ... | stop @" is a fill).
_KINDS = [
    # A request that couldn't reach the backend (its restart for a deploy, every
    # running algo logs a few; seen 2026-11-27 12:15) is not an algo error: the
    # backend being down is alerted on its own (Discord notifier, /health).
    (
        "info",
        re.compile(
            r"failed: (?:ConnectError|ConnectTimeout|ReadError|ReadTimeout|RemoteProtocolError)"
            r"|using the last good snapshot"
        ),
    ),
    ("error", re.compile(r"error|failed|FAILED|unavailable", re.IGNORECASE)),
    # order flow's entry ("scalp open 36 @ 137.62 (target ... stop ...)") and the pairs residual book's legs
    # ("residual open short vs XLV (...): SELL 32/32"; "SELL 0/4" = nothing filled) are fills too
    (
        "fill",
        re.compile(
            r"\bfilled\b|\bentered\b|BOUGHT|rotated in|pair open|partial fill|scalp open"
            r"|residual (?:open|hedge)\b.*: (?:BUY|SELL) [1-9]\d*/"
        ),
    ),
    (
        "exit",
        re.compile(r"\bexited\b|\bexit\b|closed|SOLD|rotated out|flatten|banked|unwinding"),
    ),
    ("order", re.compile(r"\b(BUY|SELL)\b")),
    ("risk", re.compile(r"stop(?!ping)|trail|breakeven|paused|cooldown|loss limit|suppressed")),
    ("skip", re.compile(r"skip|drop:|did not fill|unfilled|no trade|deferred")),
]
# Process lifecycle lines (start banner, stop/flatten requests) are info,
# whatever words they contain ("stop=1.5x", "closing ... positions").
# "posted to ..." = the Discord notifier's record of a message it sent (#262): the message itself may say
# "error" (an alert about another algo's errors) and must not count as one (12-01 15:55 alert loop).
# "[SYM] study: ..." = what the trading agent decided and why, in the model's words (agents/desk.py).
_LIFECYCLE = re.compile(
    r"^(algo running via|flatten requested|flatten finished|stopping \(|posted to [a-z]+: "
    r"|\[[A-Z0-9 ./]+\] (?:sort|study|review): )"
)
_LINE = re.compile(r"^\[(?P<time>[\d\-: ]+)\]\s*(?P<text>.*)$")
_SYMBOL = re.compile(r"^\[(?P<sym>[A-Z0-9./]+)\]")
_REALIZED = re.compile(r"(?:realized|pnl)=(?P<v>[+-]?\d+(?:\.\d+)?)")
_SESSIONS_BANNER = re.compile(r"\bsessions=(?P<s>[A-Z,]+)")
_RUN_FILE = re.compile(r"^(?P<key>.+)_(?P<ts>\d{8}_\d{6})\.log$")


def classify(text: str) -> str:
    if _LIFECYCLE.match(text):
        return "info"
    for kind, pattern in _KINDS:
        if pattern.search(text):
            return kind
    return "info"


def parse_line(raw: str) -> dict:
    raw = raw.rstrip("\n")
    m = _LINE.match(raw)
    time, text = (m["time"], m["text"]) if m else (None, raw)
    sym = _SYMBOL.match(text)
    return {
        "time": time,
        "text": text,
        "kind": classify(text),
        "symbol": sym["sym"] if sym else None,
    }


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by another user
    except OSError:
        return False
    return True


class AlgoService:
    def __init__(self, log_dir: str = LOG_DIR) -> None:
        self.log_dir = log_dir
        # Algos this backend launched. Covers the gap before an algo writes
        # its pid marker, and lets us reap our own children.
        self._procs: dict[str, subprocess.Popen] = {}
        # path -> ((mtime, size), summary): logs only grow, so re-read on change.
        self._summary_cache: dict[str, tuple[tuple[float, int], dict]] = {}

    def _latest_log(self, key: str) -> str | None:
        try:
            names = os.listdir(self.log_dir)
        except OSError:
            return None
        runs = [
            n for n in names if (m := _RUN_FILE.match(n)) and m["key"] == key and n.endswith(".log")
        ]
        return os.path.join(self.log_dir, max(runs)) if runs else None

    def owned(self, key: str) -> dict[str, float]:
        """Symbols -> shares the algo opened and still holds (its ownership
        ledger, logs/<key>.owned.json, kept by algo/utils/ledger.py)."""
        return {s: shares for s, (shares, _) in self._ledger(key).items()}

    def _ledger(self, key: str) -> dict[str, tuple[float, float]]:
        """Symbols -> (shares, last update as a unix time) from the ledger."""
        try:
            with open(os.path.join(self.log_dir, f"{key}.owned.json")) as f:
                data = json.load(f)
        except OSError, ValueError:
            return {}
        return {
            s: (float(e.get("shares") or 0), float(e.get("updated") or 0))
            for s, e in data.items()
            if isinstance(e, dict) and e.get("shares")
        }

    @staticmethod
    def held_stock() -> dict[str, float] | None:
        """Signed stock shares the account holds, by symbol, from the IB
        session's own position state (no request), or None while not connected:
        then nobody can tell a stale ledger entry from a real position."""
        if not ib_connection.connected:
            return None
        held: dict[str, float] = {}
        for p in ib_connection.get_ib().positions():
            if p.contract.secType == "STK" and p.position:
                held[p.contract.symbol] = held.get(p.contract.symbol, 0.0) + float(p.position)
        return held

    @staticmethod
    def working_orders() -> list[dict] | None:
        """This IB session's open orders (no request: ib_async's own state;
        the algos' orders all go through this backend's client), or None
        while not connected."""
        if not ib_connection.connected:
            return None
        return [
            {
                "orderId": t.order.orderId,
                "symbol": t.contract.symbol,
                "secType": t.contract.secType,
                "action": t.order.action,
                "orderType": t.order.orderType,
                "quantity": float(t.order.totalQuantity),
                "status": t.orderStatus.status,
                "orderRef": t.order.orderRef,
            }
            for t in ib_connection.get_ib().openTrades()
            if t.contract.secType == "STK"
        ]

    def _running_pid(self, key: str) -> int | None:
        proc = self._procs.get(key)
        if proc is not None:
            if proc.poll() is None:  # also reaps it once it has exited
                return proc.pid
            del self._procs[key]
        try:
            with open(os.path.join(self.log_dir, f"{key}.pid")) as f:
                pid = int(f.read().strip())
        except OSError, ValueError:
            return None
        return pid if _pid_alive(pid) else None

    @staticmethod
    def _algo(key: str) -> dict:
        algo = _BY_KEY.get(key)
        if algo is None:
            raise NotFoundError(f"Unknown algo '{key}'")
        return algo

    def start(self, key: str, sessions: list[str] | None = None) -> dict:
        """Launch an algo as a detached process. Refuses if it's already
        running. ``sessions`` (algos with configurable sessions only) picks
        the sessions it trades, passed via its session env variable. The
        algo's ``run_env`` (its pinned configuration) is set on top of the
        backend's environment. An agent (``order_tags.paper_only``) starts on a
        connected paper account only."""
        algo = self._algo(key)
        if paper_only(algo_ref(key)) and ib_connection.mode != "paper_trading":
            raise PaperOnlyError(f"{algo['title']} starts on a paper account only")
        if (pid := self._running_pid(key)) is not None:
            raise BadRequestError(f"{algo['title']} is already running (pid {pid})")
        env = {**os.environ, **algo.get("run_env", {})}
        if sessions is not None:
            allowed = algo.get("configurable_sessions")
            if not allowed:
                raise BadRequestError(f"{algo['title']} trades fixed sessions: {algo['sessions']}")
            chosen = [s for s in allowed if s in {x.upper() for x in sessions}]
            if not chosen or len(chosen) != len(set(sessions)):
                raise BadRequestError(f"sessions must be a non-empty subset of {allowed}")
            env[algo["session_env"]] = ",".join(chosen)
        os.makedirs(self.log_dir, exist_ok=True)
        console = os.path.join(self.log_dir, f"{key}.console.log")
        with open(console, "ab") as out:
            out.write(f"\n--- started {datetime.now():%Y-%m-%d %H:%M:%S} ---\n".encode())
            out.flush()
            proc = subprocess.Popen(
                [sys.executable, os.path.join(ALGO_DIR, algo["script"])],
                cwd=REPO_ROOT,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,  # survives backend reloads / Ctrl+C
                env=env,
            )
        self._procs[key] = proc
        self._save_launch(key, proc.pid, algo.get("run_env", {}))
        deadline = time.monotonic() + START_CHECK_SECONDS
        while time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.1)
        if proc.poll() is not None:
            del self._procs[key]
            raise BadRequestError(
                f"{algo['title']} exited immediately (code {proc.returncode}): "
                f"{self._console_tail(console)}"
            )
        return {
            "key": key,
            "pid": proc.pid,
            "status": "started",
            "sessions": env.get(algo.get("session_env") or "", "").split(",") if sessions else None,
            "run_env": algo.get("run_env", {}),
        }

    def _launch_path(self, key: str) -> str:
        return os.path.join(self.log_dir, f"{key}.run_env.json")

    def _save_launch(self, key: str, pid: int, run_env: dict) -> None:
        """Remember the pinned configuration this process was started with:
        an algo reads its env once, so a later registry change (a new
        PAPER_SYMBOLS split, say) only applies after a restart."""
        try:
            with open(self._launch_path(key), "w") as f:
                json.dump({"pid": pid, "run_env": run_env}, f)
        except OSError:
            pass

    def run_env_stale(self, key: str, pid: int | None) -> dict | None:
        """For a running algo: the run_env variables whose value in the
        registry differs from what its process was started with, as
        {name: {"running": old, "current": new}} ({} = up to date). None when
        that's unknown (not running, or not started by this backend)."""
        if pid is None:
            return None
        try:
            with open(self._launch_path(key)) as f:
                launch = json.load(f)
        except OSError, ValueError:
            return None
        if not isinstance(launch, dict) or launch.get("pid") != pid:
            return None
        old = launch.get("run_env") or {}
        new = self._algo(key).get("run_env", {})
        return {
            name: {"running": old.get(name), "current": new.get(name)}
            for name in sorted(set(old) | set(new))
            if old.get(name) != new.get(name)
        }

    @staticmethod
    def code_stale(algo: dict, started: float | None) -> list[str] | None:
        """For a running algo: the project files its script imports (directly or through
        other project files) that changed after its process started, relative to the repo
        ([] = up to date). A process keeps the code it imported, so a deploy reaches it only
        after a restart. None when not running or its start time is unknown."""
        if started is None:
            return None
        script = os.path.join(ALGO_DIR, algo["script"])
        files = code_age.import_closure(script, [ALGO_DIR, os.path.dirname(ALGO_DIR)])
        return code_age.changed_since(files, started, REPO_ROOT)

    def stop(self, key: str, flatten: bool = False) -> dict:
        """Signal a running algo to stop. With ``flatten`` it first closes its
        own positions (that can take a while, so this returns at once with
        status "flattening"); otherwise wait briefly for a clean exit."""
        algo = self._algo(key)
        pid = self._running_pid(key)
        if pid is None:
            raise BadRequestError(f"{algo['title']} is not running")
        try:
            os.kill(pid, signal.SIGUSR1 if flatten else signal.SIGINT)
        except ProcessLookupError:
            return {"key": key, "pid": pid, "status": "stopped"}
        if flatten:
            return {"key": key, "pid": pid, "status": "flattening"}
        deadline = time.monotonic() + STOP_WAIT_SECONDS
        while time.monotonic() < deadline:
            if self._running_pid(key) is None:
                return {"key": key, "pid": pid, "status": "stopped"}
            time.sleep(0.2)
        return {"key": key, "pid": pid, "status": "stopping"}

    @staticmethod
    def _console_tail(path: str, lines: int = 6) -> str:
        try:
            with open(path, errors="replace") as f:
                tail = deque((ln.strip() for ln in f if ln.strip()), maxlen=lines)
        except OSError:
            return "(no output)"
        return " | ".join(tail) or "(no output)"

    def _summarize(self, path: str) -> dict:
        stat = os.stat(path)
        sig = (stat.st_mtime, stat.st_size)
        cached = self._summary_cache.get(path)
        if cached and cached[0] == sig:
            return cached[1]

        counts = {kind: 0 for kind, _ in _KINDS} | {"info": 0}
        realized, lines, last = 0.0, 0, None
        symbols: dict[str, None] = {}  # symbols this run got fills in, first-seen order
        sessions = None  # from the start banner of algos with configurable sessions
        with open(path, errors="replace") as f:
            for raw in f:
                if not raw.strip():
                    continue
                entry = parse_line(raw)
                counts[entry["kind"]] += 1
                if entry["kind"] == "fill" and entry["symbol"]:
                    symbols[entry["symbol"]] = None
                if entry["kind"] == "exit" and (m := _REALIZED.search(entry["text"])):
                    realized += float(m["v"])
                lines += 1
                last = entry
                if sessions is None and (m := _SESSIONS_BANNER.search(entry["text"])):
                    sessions = m["s"].split(",")
        started = _RUN_FILE.match(os.path.basename(path))["ts"]
        summary = {
            "file": os.path.basename(path),
            "started_at": datetime.strptime(started, "%Y%m%d_%H%M%S").isoformat(),
            "last_activity": datetime.fromtimestamp(stat.st_mtime).isoformat(),
            "lines": lines,
            "counts": counts,
            "realized": round(realized, 2),
            "symbols": list(symbols),
            "sessions": sessions,
            "last_line": last,
        }
        self._summary_cache[path] = (sig, summary)
        return summary

    def list_algos(
        self, held: dict[str, float] | None = None, orders: list[dict] | None = None
    ) -> list[dict]:
        """``held``: the account's signed stock positions (default: read from
        the IB session). A stopped algo's ledger only shrinks when it runs
        again, so its ``owned`` is cut to what the account still holds on the
        same side; entries dropped that way are listed in ``owned_stale``. A
        running algo's entries are cut the same way once they are older than
        OWNED_SETTLE_SECONDS (younger ones are fresh fills the positions may not
        show yet). With no position data nothing is cut. The file is never
        changed here: the algo shrinks its own ledger."""
        if held is None:
            held = self.held_stock()
        if orders is None:
            orders = self.working_orders()
        pids = {a["key"]: self._running_pid(a["key"]) for a in ALGOS}
        starts = code_age.started_at([p for p in pids.values() if p is not None])
        result = []
        for algo in ALGOS:
            path = self._latest_log(algo["key"])
            pid = pids[algo["key"]]
            run = self._summarize(path) if path else None
            ledger = self._ledger(algo["key"])
            owned = {s: sh for s, (sh, _) in ledger.items()}
            stale: list[str] = []
            pending: set[str] = set()
            if held is not None:
                # A stopped algo's ledger only shrinks when it runs again; a
                # running one's only when it next reads positions, which an idle
                # algo may not do for hours (ORB after its 12:55 flatten, 11-27).
                # Fresh fills stay as they are: the account's positions lag them.
                now = time.time()
                settled = {
                    s: sh
                    for s, (sh, upd) in ledger.items()
                    if pid is None or now - upd >= OWNED_SETTLE_SECONDS
                }
                cut, stale = held_part(settled, held)
                owned = {**{s: sh for s, sh in owned.items() if s not in settled}, **cut}
                # Fresh fills the account doesn't hold (yet, or any more: top trade rate's ARM
                # 2026-12-03 was bought back 33 s after its entry, and read "NO stop" until the
                # window ended): their missing stop is a state in flux, not a gap.
                pending = {
                    s for s, sh in owned.items() if s not in settled and sh * held.get(s, 0.0) <= 0
                }
            result.append(
                {
                    **algo,
                    "running": pid is not None,
                    "pid": pid,
                    # What this run trades (or the last run traded).
                    "active_sessions": (run or {}).get("sessions") or algo["sessions"],
                    # Symbols -> shares this algo opened and still holds.
                    "owned": owned,
                    # Ledger symbols the account no longer holds (stopped algo).
                    "owned_stale": stale,
                    # Per owned symbol: shares covered by working exit stops (None: no IB).
                    "protection": None
                    if orders is None or not algo.get("trades", True)
                    else protection(
                        owned, orders, algo["key"], algo["key"] not in NO_BROKER_STOPS, pending
                    ),
                    # Pinned run_env changed since this process started (restart to apply).
                    "run_env_stale": self.run_env_stale(algo["key"], pid),
                    # Project files it imports changed since this process started (restart to apply).
                    "code_stale": self.code_stale(algo, starts.get(pid) if pid else None),
                    "last_run": run,
                }
            )
            if "records" in algo:
                result[-1]["recording"] = recording_status(algo["records"], now_ny())
        return result

    def tail(self, key: str, lines: int = 200) -> dict:
        self._algo(key)
        path = self._latest_log(key)
        if path is None:
            return {"key": key, "file": None, "lines": []}
        with open(path, errors="replace") as f:
            tail = deque((ln for ln in f if ln.strip()), maxlen=lines)
        return {
            "key": key,
            "file": os.path.basename(path),
            "lines": [parse_line(ln) for ln in tail],
        }


algo_service = AlgoService()
