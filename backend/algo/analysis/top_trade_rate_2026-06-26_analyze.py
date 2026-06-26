"""top_trade_rate_algo — analysis of the full RTH run (14:23–16:00).

Realized trades + graduated-to-trailing (open, unrealized at trigger).
Goal: see WHERE the edge lives by entry price, to tune the price band without
overfitting to any single name.
"""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

# (symbol, entry_price, pnl, kind)  kind: realized | open(graduated) | adopted | phantom
trades = [
    ("IVF",   2.46, 136.38, "realized"),
    ("AMC",   2.06,  40.15, "realized"),
    ("SNXX", 37.85,  13.14, "realized"),
    ("CBRG",  4.06,  -2.93, "realized"),
    ("SSPC", 13.25,  -4.14, "realized"),
    ("MARA", 14.76,  -6.80, "realized"),
    ("ARDX",  5.61,  -7.02, "realized"),
    ("SDOT", 21.61,  -8.64, "realized"),
    ("CBRS",182.01,  -6.14, "realized"),
    ("WDC", 591.69,  -6.84, "realized"),
    ("FAST", 47.62,  -6.50, "adopted"),
    ("WULF", 26.76,  -6.34, "adopted"),
    ("AAPL",280.32,   0.00, "phantom"),
    ("BE",  270.20,   0.00, "phantom"),
    ("BHC",   4.85,   0.00, "phantom"),
    ("VGZ",   2.12,   0.00, "phantom"),
    # graduated to trailing, still open at close (P&L at trigger, unrealized)
    ("GENI",  6.04,  15.50, "open"),
    ("ON",   89.73,  14.39, "open"),
    ("FMC",  11.50,  14.18, "open"),
    ("AQST",  4.31,  13.92, "open"),
    ("EXTR", 31.11,  12.96, "open"),
    ("ASPI",  6.01,  12.90, "open"),
    ("CCXI", 13.38,  11.77, "open"),
    ("GTM",   2.83,  11.66, "open"),
]

real = [t for t in trades if t[3] == "realized"]
print("Realized net:", round(sum(t[2] for t in real), 2))
print("Incl adopted/phantom:", round(sum(t[2] for t in trades if t[3] in
      ("realized", "adopted", "phantom")), 2))

# ---- price-bucket net realized (entry decisions only: realized+phantom, excl adopted) ----
buckets = [(0, 3, "<$3"), (3, 5, "$3-5"), (5, 15, "$5-15"),
           (15, 50, "$15-50"), (50, 150, "$50-150"), (150, 1e9, ">$150")]
entry_trades = [t for t in trades if t[3] in ("realized", "phantom")]
net = []
for lo, hi, lbl in buckets:
    s = sum(t[2] for t in entry_trades if lo <= t[1] < hi)
    net.append(s)
    print(f"{lbl:8} net {s:+.2f}  ({[t[0] for t in entry_trades if lo<=t[1]<hi]})")

fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(16, 6.5))

# Panel 1: net realized P&L by entry-price bucket
labels = [b[2] for b in buckets]
colors = ["#2ca02c" if v >= 0 else "#d62728" for v in net]
ax1.bar(labels, net, color=colors, edgecolor="k")
for i, v in enumerate(net):
    ax1.annotate(f"{v:+.0f}", (i, v), ha="center",
                 va="bottom" if v >= 0 else "top", fontsize=10, weight="bold")
ax1.axhline(0, color="k", lw=0.8)
ax1.set_ylabel("net realized P&L ($)")
ax1.set_title("Where the edge lives — net realized P&L by entry price\n"
              "(<$3 = +176, the whole day; >$150 = pure loss, all 1–4 share names)",
              fontsize=11, weight="bold")
ax1.grid(axis="y", alpha=0.25)

# Panel 2: per-trade scatter, price (log) vs P&L
style = {"realized": ("o", "realized"), "open": ("^", "open/trailing (unrealized)"),
         "adopted": ("s", "adopted (legacy)"), "phantom": ("x", "phantom +0.00")}
seen = set()
for sym, px, pnl, kind in trades:
    m, lbl = style[kind]
    c = "#2ca02c" if pnl > 0 else ("#d62728" if pnl < 0 else "#888")
    ax2.scatter(px, pnl, marker=m, s=90, color=c, edgecolor="k" if kind != "phantom" else None,
                label=lbl if lbl not in seen else None, zorder=5)
    seen.add(lbl)
    if abs(pnl) > 8 or kind == "phantom":
        ax2.annotate(sym, (px, pnl), textcoords="offset points", xytext=(5, 4), fontsize=8)
ax2.axhline(0, color="k", lw=0.8)
ax2.axvline(5.0, color="#888", ls="--", lw=1.2)
ax2.annotate("repo MIN_PRICE=5\n(would block IVF+AMC!)", (5.0, 90), fontsize=8.5,
             color="#444", ha="right", rotation=90, va="top")
ax2.axvline(2.0, color="#2ca02c", ls=":", lw=1.4)
ax2.annotate("proposed\nMIN_PRICE=2", (2.0, -9), fontsize=8.5, color="#2ca02c", ha="center")
ax2.axvline(150, color="#d62728", ls=":", lw=1.4)
ax2.annotate("MIN_SHARES=5 caps\nprice ≈ $150", (150, 60), fontsize=8.5, color="#b00",
             ha="right", rotation=90, va="top")
ax2.axvspan(2.0, 150, color="#2ca02c", alpha=0.05)
ax2.set_xscale("log")
ax2.set_xlabel("entry price ($, log)")
ax2.set_ylabel("P&L ($)")
ax2.set_title("Per-trade P&L vs entry price — keep the $2–$150 band", fontsize=11, weight="bold")
ax2.legend(loc="upper center", fontsize=8, ncol=2)
ax2.grid(alpha=0.25)

fig.suptitle("top_trade_rate_algo — full RTH run review (net realized +$134)",
             fontsize=14, weight="bold")
fig.tight_layout(rect=[0, 0, 1, 0.96])
out = "/tmp/claude-0/-home-user-ibclient/8cc1fb01-627c-5dd4-a74e-6fe4ccd44850/scratchpad/ttr_review.png"
fig.savefig(out, dpi=130, bbox_inches="tight")
print("saved", out)
