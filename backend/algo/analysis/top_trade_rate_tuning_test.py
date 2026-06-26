"""Confirm the tuned filters: $2-150 price band + phantom-exit grace."""
import asyncio, sys, importlib.util
from datetime import timedelta
spec = importlib.util.spec_from_file_location(
    "ttr", "/home/user/ibclient/backend/algo/top_trade_rate_algo.py")
ttr = importlib.util.module_from_spec(spec); spec.loader.exec_module(ttr)

PASS = True
def check(name, cond):
    global PASS; PASS = PASS and cond
    print(("PASS" if cond else "FAIL"), "-", name)

UPTREND = {"success": True, "data": [
    {"high": 10, "low": 9.8, "close": 9.9 + i*0.05, "volume": 1000} for i in range(12)]}

def patch(a, price):
    async def _get(path, params=None):
        if path.startswith("/market/price/"):
            return {"success": True, "data": {"price": price}}
        if path.startswith("/market/history/"):
            return UPTREND
        return None
    a._get = _get

async def main():
    rank = {"X": 0}; n = 1
    # price band: below $2 and above ~$150 must be rejected; mid kept
    for px, want, why in [(1.50, False, "below MIN_PRICE 2.0"),
                          (3.00, True,  "in band"),
                          (600.0, False, "1 share < MIN_SHARES (price>~$150)")]:
        a = ttr.TopTradeRateAlgo(); patch(a, px)
        a.potential_trading_list = {"X"}
        cand = await a._score_candidate("X", rank, n)
        check(f"price ${px}: {'kept' if want else 'rejected'} ({why})",
              (cand is not None) == want)
        await a.close()

    # phantom-exit grace: fresh position with port missing is NOT booked as exit
    a = ttr.TopTradeRateAlgo()
    async def _get_empty(path, params=None):
        if path == "/positions/": return {"success": True, "data": []}
        return None
    a._get = _get_empty
    fresh = ttr.ActivePosition("X", 100, 3.0, ttr.now_ny(), last_market_price=3.0)
    a.active_positions = {"X": fresh}
    await a.monitor_positions()
    check("fresh missing position NOT exited (grace holds)", "X" in a.active_positions)

    aged = ttr.ActivePosition("X", 100, 3.0,
                              ttr.now_ny() - timedelta(seconds=60), last_market_price=3.0)
    a.active_positions = {"X": aged}
    await a.monitor_positions()
    check("aged missing position IS exited", "X" not in a.active_positions)
    await a.close()

    print("\nRESULT:", "ALL PASS" if PASS else "FAILURES")
    sys.exit(0 if PASS else 1)

asyncio.run(main())
