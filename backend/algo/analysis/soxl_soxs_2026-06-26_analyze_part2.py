"""Extended review using the full 2026-06-26 log (pre-market + RTH open).

Headline new finding: the orphaned-resting-order bug doesn't just mess up exits,
it makes the algo *accumulate* far beyond the intended $1000 notional. The SELL
quantities in the log are ground truth for what was actually held at each exit:
    SOXS  250 -> 492 -> 735      (1x -> 2x -> 3x)
    SOXL    4 -> 12              (1x -> 3x)
Plus an 8.5-min /market/price 500 outage that blinded the algo AND disabled the
software stop (which returns False when price is None).
"""

from datetime import datetime

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt


def t(hms):
    return datetime.strptime("2026-06-26 " + hms, "%Y-%m-%d %H:%M:%S")


TARGET = 1000.0

# Exit attempts: (time, symbol, shares being sold = shares actually held, approx px)
exits = [
    ("06:04:24", "SOXS", 250, 4.01, "filled"),
    ("08:41:31", "SOXS", 250, 4.02, "filled"),
    ("09:22:50", "SOXS", 492, 4.08, "filled"),  # 2x  <-- orphan accumulation
    ("09:27:42", "SOXS", 735, 4.07, "unfilled"),  # 3x  <-- orphan accumulation
    ("10:09:15", "SOXS", 243, 4.10, "filled-later"),
    ("10:21:37", "SOXL", 12, 228.87, "filled"),  # 3x  <-- orphan accumulation
    ("10:25:31", "SOXL", 4, 228.01, "filled"),
]

fig = plt.figure(figsize=(16, 10))
gs = fig.add_gridspec(2, 1, height_ratios=[1.25, 1.0], hspace=0.32)

# ===== Panel 1: position notional vs intended (the new headline) =====
ax = fig.add_subplot(gs[0])
xs = [t(e[0]) for e in exits]
notional = [e[2] * e[3] for e in exits]
colors = [
    "#2ca02c" if n <= 1.4 * TARGET else ("#ff7f0e" if n <= 2.4 * TARGET else "#d62728")
    for n in notional
]
bars = ax.bar(xs, notional, width=0.006, color=colors, edgecolor="k", zorder=3)
for e, n, b in zip(exits, notional, bars, strict=True):
    ax.annotate(
        f"{e[1]} {e[2]}sh\n${n:,.0f}\n({n / TARGET:.1f}x)",
        (b.get_x() + b.get_width() / 2, n),
        ha="center",
        va="bottom",
        fontsize=8.5,
        weight="bold",
    )
ax.axhline(TARGET, color="#1f3b73", ls="--", lw=1.6, label="intended notional $1,000")
for m in (2, 3):
    ax.axhline(TARGET * m, color="#999", ls=":", lw=1, alpha=0.7)
    ax.annotate(f"{m}x", (xs[0], TARGET * m), color="#999", fontsize=8, va="bottom")
ax.set_ylabel("position size at exit ($ notional)")
ax.set_title(
    "NEW FINDING — runaway accumulation: 'SELL' quantities prove the algo held "
    "2–3x the intended $1,000\n(orphaned resting BUY limits fill later and stack)",
    fontsize=12,
    weight="bold",
)
ax.legend(loc="upper left", fontsize=9)
ax.grid(alpha=0.25, axis="y")
ax.set_ylim(0, 3400)

# ===== Panel 2: session order/health timeline =====
ax2 = fig.add_subplot(gs[1])


# order outcome events (time, symbol, outcome)
def span(a, b):
    return (t(a), (t(b) - t(a)))


lanes = {"SOXS": 1, "SOXL": 0}
# plot fills, unfilled, errors as scatter on two lanes
fills = [
    ("05:48:33", "SOXS"),
    ("06:04:23", "SOXS"),
    ("07:17:00", "SOXL"),
    ("08:22:58", "SOXL"),
    ("08:31:33", "SOXL"),
    ("08:36:42", "SOXL"),
    ("08:37:01", "SOXS"),
    ("09:15:12", "SOXS"),
    ("09:22:35", "SOXS"),
    ("09:23:09", "SOXS"),
    ("09:35:31", "SOXS"),
    ("10:09:15", "SOXS"),
    ("10:14:05", "SOXL"),
    ("10:21:36", "SOXL"),
    ("10:23:41", "SOXL"),
    ("10:25:31", "SOXL"),
]
unfilled = [
    ("07:33:18", "SOXL"),
    ("08:26:07", "SOXL"),
    ("08:26:46", "SOXL"),
    ("08:27:25", "SOXL"),
    ("08:28:04", "SOXL"),
    ("08:28:43", "SOXL"),
    ("08:29:39", "SOXL"),
    ("08:32:10", "SOXL"),
    ("08:32:49", "SOXL"),
    ("08:33:28", "SOXL"),
    ("08:34:06", "SOXL"),
    ("08:34:45", "SOXL"),
    ("08:35:24", "SOXL"),
    ("08:36:03", "SOXL"),
    ("08:42:05", "SOXS"),
    ("09:07:42", "SOXS"),
    ("09:08:21", "SOXS"),
    ("09:14:34", "SOXS"),
    ("09:27:42", "SOXS"),
    ("09:28:21", "SOXS"),
    ("09:29:00", "SOXS"),
    ("09:29:39", "SOXS"),
    ("09:30:18", "SOXS"),
    ("09:34:14", "SOXS"),
    ("09:34:53", "SOXS"),
    ("10:09:54", "SOXS"),
    ("10:10:33", "SOXS"),
    ("10:11:12", "SOXS"),
    ("10:11:50", "SOXS"),
    ("10:24:00", "SOXL"),
]
errors = [f"10:0{m}" for m in range(0, 9)]  # 10:00-10:08 wall

ax2.scatter(
    [t(a) for a, s in fills],
    [lanes[s] for a, s in fills],
    marker="o",
    s=55,
    color="#2ca02c",
    edgecolor="k",
    zorder=5,
    label="fill / entry",
)
ax2.scatter(
    [t(a) for a, s in unfilled],
    [lanes[s] for a, s in unfilled],
    marker="x",
    s=55,
    color="#d62728",
    zorder=5,
    label="unfilled order",
)
# 500-error outage window
ax2.axvspan(t("10:00:15"), t("10:08:39"), color="#d62728", alpha=0.18, zorder=1)
ax2.annotate(
    "8.5-min /market/price 500 wall\n→ algo can't exit AND\nsoftware stop disabled\n"
    "(243 SOXS held naked)",
    (t("10:04:00"), 0.5),
    ha="center",
    fontsize=9,
    color="#b00",
    weight="bold",
    bbox=dict(boxstyle="round", fc="#fff3f3", ec="#d62728"),
)
# RTH open line
ax2.axvline(t("09:30:00"), color="#1f3b73", ls="--", lw=1)
ax2.annotate("RTH open", (t("09:30:00"), 1.35), color="#1f3b73", fontsize=8)
# accumulation callouts
for ta, txt in [("09:22:50", "held 492 (2x)"), ("09:27:42", "held 735 (3x)")]:
    ax2.annotate(
        txt,
        (t(ta), 1.0),
        (t(ta), 1.28),
        ha="center",
        fontsize=8,
        color="#d62728",
        arrowprops=dict(arrowstyle="->", color="#d62728"),
    )
ax2.annotate(
    "held 12 (3x)",
    (t("10:21:36"), 0.0),
    (t("10:21:36"), 0.32),
    ha="center",
    fontsize=8,
    color="#d62728",
    arrowprops=dict(arrowstyle="->", color="#d62728"),
)

ax2.set_yticks([0, 1])
ax2.set_yticklabels(["SOXL", "SOXS"])
ax2.set_ylim(-0.45, 1.55)
ax2.set_xlabel("time (US/Eastern)")
ax2.set_title(
    "Order-outcome & health timeline — unfilled clusters confirm the fill-failure / "
    "orphaned-order findings",
    fontsize=11,
)
ax2.legend(loc="lower left", fontsize=8.5, ncol=2)
ax2.grid(alpha=0.2, axis="x")

for a in (ax, ax2):
    a.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    a.xaxis.set_major_locator(mdates.MinuteLocator(interval=30))
    a.set_xlim(t("05:40:00"), t("10:35:00"))

fig.suptitle(
    "SOXL/SOXS algo — 2026-06-26 full session: confirmations + new findings",
    fontsize=15,
    weight="bold",
    y=0.97,
)
out = "/tmp/claude-0/-home-user-ibclient/8cc1fb01-627c-5dd4-a74e-6fe4ccd44850/scratchpad/soxl_soxs_review_part2.png"
fig.savefig(out, dpi=130, bbox_inches="tight")
print("saved", out)
