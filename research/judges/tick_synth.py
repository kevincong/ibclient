import csv
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

NY = ZoneInfo("America/New_York")
def make(root, days, k, seed=1):
    rng = np.random.default_rng(seed)
    for day in days:
        d0 = datetime.fromisoformat(f"{day}T09:30:00").replace(tzinfo=NY).timestamp()
        n = 6.5 * 3600 * 5; ts = d0 + np.sort(rng.uniform(0, 6.5 * 3600, int(n)))
        dt = np.diff(ts, prepend=ts[0])
        m = np.zeros(len(ts))
        for i in range(1, len(ts)):
            m[i] = m[i-1] * np.exp(-dt[i] / 3.0) + rng.normal(0, 0.35) * np.sqrt(1 - np.exp(-2 * dt[i] / 3.0))
        m = np.clip(m, -0.95, 0.95)
        mid = 700 * np.exp(np.cumsum(k * m * dt * 1e-4 + rng.normal(0, 1e-4 * 0.4, len(ts)) * np.sqrt(dt) ))
        bid = np.floor(mid * 100) / 100; ask = np.round(bid + 0.01, 2)  # whole cents, one-tick spread, as SPY / QQQ quote
        bs = np.round(500 * (1 + m)); a_s = np.round(500 * (1 - m))
        for sym in ("SPY", "QQQ"):
            f = os.path.join(root, day); os.makedirs(f, exist_ok=True)
            with open(f"{f}/{sym}_quotes.csv", "w", newline="") as fh:
                w = csv.writer(fh); w.writerow(["ts", "bid", "ask", "bid_size", "ask_size"])
                for r in zip(ts, bid, ask, bs, a_s, strict=False):
                    w.writerow([round(r[0], 3), *r[1:]])
            tt = ts[::5]; px = np.where(rng.random(len(tt)) < 0.5, ask[::5], bid[::5])
            with open(f"{f}/{sym}_trades.csv", "w", newline="") as fh:
                w = csv.writer(fh); w.writerow(["ts", "price", "size", "exchange", "conditions", "unreported", "past_limit"])
                for a, b in zip(tt, px, strict=False):
                    w.writerow([round(a, 3), b, 100, "NSDQ", "", 0, 0])
make(sys.argv[1], ["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12"], float(sys.argv[2]))
