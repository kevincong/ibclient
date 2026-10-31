"""Reconstruct SOXL/SOXS price + signal from the 06-26 algo run log and plot
order placements against the technical picture.

Prices are reconstructed from the algo's own marketable-limit math:
    BUY  limit = last * (1 + 0.005)  ->  last = limit / 1.005
    SELL limit = last * (1 - 0.005)  ->  last = limit / 0.995
Fills are the *actual executable* prices reported by the backend.
"""

from datetime import datetime

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
from matplotlib.patches import Patch

SLIP = 0.005


def last_from_buy(lim):
    return lim / (1 + SLIP)


def last_from_sell(lim):
    return lim / (1 - SLIP)


def t(hms):
    return datetime.strptime("2026-06-26 " + hms, "%Y-%m-%d %H:%M:%S")


# ---- order events parsed from the log ----
# kind: BUY / SELL ; outcome: fill price or None (unfilled)
SOXL = [
    dict(ts="07:17:00", kind="BUY", lim=231.10, fill=230.29),
    dict(ts="07:33:18", kind="SELL", lim=229.32, fill=None),  # resting -> silent fill later
    dict(ts="08:22:58", kind="BUY", lim=230.95, fill=228.50),
    dict(ts="08:26:07", kind="SELL", lim=228.60, fill=None),
    dict(ts="08:26:46", kind="SELL", lim=229.02, fill=None),
    dict(ts="08:27:25", kind="SELL", lim=228.84, fill=None),
    dict(ts="08:28:04", kind="SELL", lim=229.02, fill=None),
    dict(ts="08:28:43", kind="SELL", lim=229.54, fill=None),
    dict(ts="08:29:39", kind="SELL", lim=229.64, fill=None),
    dict(ts="08:31:33", kind="BUY", lim=231.87, fill=228.60),
    dict(ts="08:32:10", kind="SELL", lim=229.19, fill=None),
    dict(ts="08:32:49", kind="SELL", lim=228.94, fill=None),
    dict(ts="08:33:28", kind="SELL", lim=229.25, fill=None),
    dict(ts="08:34:06", kind="SELL", lim=228.15, fill=None),
    dict(ts="08:34:45", kind="SELL", lim=227.73, fill=None),
    dict(ts="08:35:24", kind="SELL", lim=227.77, fill=None),
    dict(ts="08:36:03", kind="SELL", lim=227.96, fill=None),
    dict(ts="08:36:42", kind="SELL", lim=226.87, fill=227.13),  # finally crosses
]
SOXS = [
    dict(ts="05:48:33", kind="BUY", lim=4.02, fill=3.95),
    dict(ts="06:04:23", kind="SELL", lim=3.98, fill=4.01),
    dict(ts="08:37:01", kind="BUY", lim=4.02, fill=4.02),
    dict(ts="08:41:31", kind="SELL", lim=3.98, fill=4.02),
    dict(ts="08:42:05", kind="BUY", lim=4.02, fill=None),  # entry unfilled
]


def enrich(evs):
    for e in evs:
        e["time"] = t(e["ts"])
        e["last"] = last_from_buy(e["lim"]) if e["kind"] == "BUY" else last_from_sell(e["lim"])
    return evs


enrich(SOXL)
enrich(SOXS)


def ema(vals, period):
    k = 2 / (period + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


# ---- figure ----
fig = plt.figure(figsize=(16, 12))
gs = fig.add_gridspec(3, 1, height_ratios=[3.0, 1.1, 1.6], hspace=0.28)

# Regime bands (inferred from what the algo held/targeted)
BULL = "#2ca02c"
BEAR = "#d62728"
NEUT = "#9e9e9e"
regimes = [
    ("05:48:33", "06:04:24", BEAR, "BEAR  hold SOXS"),
    ("06:04:24", "07:17:00", NEUT, "flat"),
    ("07:17:00", "07:33:18", BULL, "BULL"),
    ("07:33:18", "08:22:58", NEUT, "flip→stuck long (sell unfilled)"),
    ("08:22:58", "08:26:07", BULL, "BULL"),
    ("08:26:07", "08:31:33", NEUT, "flip"),
    ("08:31:33", "08:36:03", BULL, "BULL"),
    ("08:36:03", "08:37:01", NEUT, "flip"),
    ("08:37:01", "08:41:31", BEAR, "BEAR SOXS"),
    ("08:41:31", "08:42:30", NEUT, "flat"),
]

# ============ Panel 1 : SOXL price + orders ============
ax1 = fig.add_subplot(gs[0])
xs = [e["time"] for e in SOXL]
last = [e["last"] for e in SOXL]
ax1.plot(
    xs,
    last,
    "-",
    color="#1f3b73",
    lw=1.4,
    alpha=0.7,
    zorder=3,
    label="SOXL snapshot 'last' (what limits were computed from)",
)
# approximate EMAs over the snapshot sequence (labelled approximate)
ef, es = ema(last, 9), ema(last, 21)
ax1.plot(xs, ef, color="#ff7f0e", lw=1.1, alpha=0.85, label="EMA-9 (approx, snapshot seq)")
ax1.plot(xs, es, color="#8c564b", lw=1.1, alpha=0.85, label="EMA-21 (approx, snapshot seq)")

for e in SOXL:
    if e["kind"] == "BUY" and e["fill"]:
        ax1.scatter(e["time"], e["fill"], marker="^", s=170, color=BULL, edgecolor="k", zorder=6)
        ax1.annotate(
            f"BUY 4 @ {e['fill']:.2f}",
            (e["time"], e["fill"]),
            textcoords="offset points",
            xytext=(4, -16),
            fontsize=8,
            color=BULL,
        )
    elif e["kind"] == "SELL" and e["fill"]:
        ax1.scatter(e["time"], e["fill"], marker="v", s=170, color=BEAR, edgecolor="k", zorder=6)
        ax1.annotate(
            f"SELL 4 @ {e['fill']:.2f}\n(finally crosses)",
            (e["time"], e["fill"]),
            textcoords="offset points",
            xytext=(-10, -34),
            fontsize=8,
            color=BEAR,
        )
    elif e["kind"] == "SELL":  # unfilled
        ax1.scatter(e["time"], e["last"], marker="x", s=90, color="#555", zorder=5)

# emphasise the gap: sell-limit price (where it tried) vs executable
unf = [e for e in SOXL if e["kind"] == "SELL" and e["fill"] is None]
ax1.scatter(
    [e["time"] for e in unf],
    [e["lim"] for e in unf],
    marker="_",
    s=200,
    color="#d62728",
    alpha=0.6,
    zorder=4,
    label="unfilled SELL limit (sat above the real bid)",
)

# regime shading
for s, en, c, _ in regimes:
    ax1.axvspan(t(s), t(en), color=c, alpha=0.07, zorder=0)

ax1.set_title(
    "SOXL — order placements vs price/regime  (2026-06-26 pre-market, log-reconstructed)",
    fontsize=13,
    weight="bold",
)
ax1.set_ylabel("SOXL price ($)")
ax1.legend(loc="lower left", fontsize=8, framealpha=0.9)
ax1.grid(alpha=0.25)
ax1.set_xlim(t("07:08:00"), t("08:48:00"))  # focus on the SOXL trading window
ax1.set_ylim(226.4, 232.6)

# annotate the unfilled pile-ups
ax1.annotate(
    "6 SELL limits pile up,\nnone cross the bid\n(orphaned resting orders)",
    (t("08:28:20"), 231.9),
    fontsize=8.5,
    color="#b00",
    ha="center",
    bbox=dict(boxstyle="round", fc="#fff3f3", ec="#d62728", alpha=0.95),
)
ax1.annotate(
    "7 more SELL retries;\nprice finally drops →\nfills @227.13 (loss)",
    (t("08:41:30"), 230.4),
    fontsize=8.5,
    color="#b00",
    ha="center",
    bbox=dict(boxstyle="round", fc="#fff3f3", ec="#d62728", alpha=0.95),
)
# the spread/staleness gap callout
ax1.annotate(
    "snapshot 'last' ≈ ask (~230)\nbut executable bid ≈ 228 →\nbuys cross easily, sells don't",
    (t("07:33:18"), 230.47),
    (t("07:14:00"), 227.2),
    fontsize=8.5,
    color="#444",
    arrowprops=dict(arrowstyle="->", color="#888"),
    bbox=dict(boxstyle="round", fc="#f4f4f4", ec="#999", alpha=0.95),
)

# ============ Panel 2 : ROC indicator (the regime gate) ============
ax2 = fig.add_subplot(gs[1], sharex=ax1)
# short-horizon % change of the snapshot 'last' as a proxy for the ROC gate
roc = [0.0]
for i in range(1, len(last)):
    roc.append((last[i] - last[i - 1]) / last[i - 1] * 100)
ax2.plot(xs, roc, "-o", color="#1f3b73", ms=3, lw=1.0)
ax2.axhline(0.4, color=BULL, ls="--", lw=1, label="+0.40% BULL gate")
ax2.axhline(-0.4, color=BEAR, ls="--", lw=1, label="-0.40% BEAR gate")
ax2.axhspan(-0.4, 0.4, color=NEUT, alpha=0.10)
ax2.set_ylabel("Δ snapshot %")
ax2.legend(loc="upper left", fontsize=8, ncol=3)
ax2.grid(alpha=0.25)
ax2.set_title(
    "ROC gate (reconstructed): note how snapshot jitter flips the regime inside a tight range",
    fontsize=10,
)

# ============ Panel 3 : SOXS price + orders ============
ax3 = fig.add_subplot(gs[2])
xs2 = [e["time"] for e in SOXS]
ax3.plot(
    xs2,
    [e["last"] for e in SOXS],
    "-",
    color="#1f3b73",
    lw=1.2,
    alpha=0.7,
    label="SOXS snapshot 'last'",
)
for e in SOXS:
    if e["kind"] == "BUY" and e["fill"]:
        ax3.scatter(e["time"], e["fill"], marker="^", s=150, color=BULL, edgecolor="k", zorder=6)
        ax3.annotate(
            f"BUY 250 @ {e['fill']:.2f}",
            (e["time"], e["fill"]),
            textcoords="offset points",
            xytext=(4, 8),
            fontsize=8,
            color=BULL,
        )
    elif e["kind"] == "BUY":
        ax3.scatter(e["time"], e["last"], marker="x", s=110, color="#555", zorder=6)
        ax3.annotate(
            "BUY unfilled",
            (e["time"], e["last"]),
            textcoords="offset points",
            xytext=(4, 8),
            fontsize=8,
            color="#555",
        )
    elif e["kind"] == "SELL" and e["fill"]:
        ax3.scatter(e["time"], e["fill"], marker="v", s=150, color=BEAR, edgecolor="k", zorder=6)
        ax3.annotate(
            f"SELL 250 @ {e['fill']:.2f}",
            (e["time"], e["fill"]),
            textcoords="offset points",
            xytext=(4, -16),
            fontsize=8,
            color=BEAR,
        )
ax3.annotate(
    "+$13.75\n(only clean win)",
    (t("06:04:23"), 4.01),
    textcoords="offset points",
    xytext=(10, 6),
    fontsize=9,
    color=BULL,
    weight="bold",
)
ax3.set_ylabel("SOXS price ($)")
ax3.set_xlabel("time (US/Eastern)")
ax3.legend(loc="upper left", fontsize=8)
ax3.grid(alpha=0.25)
ax3.set_title("SOXS — order placements", fontsize=10)

for ax in (ax1, ax2, ax3):
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax.xaxis.set_major_locator(mdates.MinuteLocator(interval=15))

# legend for regime colors
fig.legend(
    handles=[
        Patch(color=BULL, alpha=0.25, label="BULL (target SOXL)"),
        Patch(color=BEAR, alpha=0.25, label="BEAR (target SOXS)"),
        Patch(color=NEUT, alpha=0.25, label="NEUTRAL / flat"),
    ],
    loc="upper right",
    fontsize=9,
    ncol=3,
    framealpha=0.9,
)

fig.suptitle(
    "SOXL/SOXS momentum algo — 2026-06-26 pre-market run review",
    fontsize=15,
    weight="bold",
    y=0.965,
)
out = "/tmp/claude-0/-home-user-ibclient/8cc1fb01-627c-5dd4-a74e-6fe4ccd44850/scratchpad/soxl_soxs_review.png"
fig.savefig(out, dpi=130, bbox_inches="tight")
print("saved", out)

# ---- P&L ledger ----
print("\n=== TRADE LEDGER ===")


def pnl(entry, exit_, sh):
    return (exit_ - entry) * sh


rows = [
    ("SOXS", "05:48", "06:04", 3.95, 4.01, 250, "+13.75", "clean win, 16m hold"),
    (
        "SOXL",
        "07:17",
        "~08:0x",
        230.29,
        229.32,
        4,
        "~-3.9*",
        "sell 'unfilled' then resting-filled, P&L never logged",
    ),
    (
        "SOXL",
        "08:22",
        "~08:3x",
        228.50,
        229.0,
        4,
        "~+2.0*",
        "silent resting fill, P&L never logged",
    ),
    ("SOXL", "08:31", "08:36", 228.60, 227.13, 4, "-6.88", "14 sell retries total before cross"),
    ("SOXS", "08:37", "08:41", 4.02, 4.02, 250, "-1.25", "round-trip scratch, commission drag"),
    ("SOXS", "08:42", "-", 4.02, None, 250, "0 (unfilled)", "entry never filled"),
]
for r in rows:
    print(f"{r[0]:5} {r[1]:>6}->{r[2]:<7} entry {r[3]:>8} sh{r[5]:>4}  pnl {r[6]:>6}  {r[7]}")
print("* = estimated; the orphaned resting fills were never recorded by the algo")
print("\nLogged net P&L: +13.75 -6.88 -1.25 = +5.62  (≈ scratch after ~9 attempts / 22 orders)")
