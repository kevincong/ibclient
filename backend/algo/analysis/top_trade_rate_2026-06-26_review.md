# top_trade_rate_algo — 2026-06-26 full RTH run review + parameter tuning

![review](./top_trade_rate_2026-06-26_review.png)

The run was net **+$134 realized** (plus ~$107 unrealized in 8 names that graduated
to a trailing stop and were still open at the close). It ran a **looser config than
the repo** — the header says `no position cap`, `MIN_PRICE` was effectively `1.0`,
and it entered 1–4 share names (so `MIN_SHARES=5` was not enforced).

## Trade ledger (entry decisions)

| outcome | trades | net |
|---|---|---|
| **winners** | IVF +136.38, AMC +40.15, SNXX +13.14, + open: GENI/ON/FMC/AQST/EXTR/ASPI/CCXI/GTM (~+107) | big |
| **losers** | SDOT −8.64, ARDX −7.02, WDC −6.84, MARA −6.80, CBRS −6.14, SSPC −4.14, CBRG −2.93 | −42 |
| **phantom +0.00** | AAPL, BE, BHC, VGZ (round-tripped in ~1s) | 0 |
| **adopted (legacy)** | FAST −6.50, WULF −6.34 | −13 |

## What the data says (net realized P&L by entry price)

| band | net | names |
|---|---|---|
| **<$3** | **+176** | IVF, AMC, VGZ |
| $3–5 | −3 | CBRG, BHC |
| $5–15 | −18 | SSPC, MARA, ARDX |
| $15–50 | +4 | SNXX, SDOT |
| $50–150 | 0 | — |
| **>$150** | **−13** | CBRS, WDC, AAPL, BE (all 1–4 share) |

Two structural facts jump out (left panel), and they drive the tuning:

1. **The edge lives in cheap, volatile names.** IVF (+136) and AMC (+40) — the
   whole day — were both **under $2.50**. The repo's `MIN_PRICE = 5.0` would have
   **blocked the entire day's profit.**
2. **High-priced names are pure bleed.** Every `>$150` name became a 1–4 share
   position where fixed slippage/spread dominates; all four lost or phantom-exited.
   `MIN_SHARES = 5` (≈ $150 cap at $750 notional) is exactly the guard for this —
   the looser deployed config bypassed it.

## Parameter changes (deliberately minimal, structural — not curve-fit)

| param | old | new | why |
|---|---|---|---|
| `MIN_PRICE` | 5.0 | **2.0** | capture the cheap-momentum band where the edge lives; floor at $2 (not $1) avoids sub-$1–2 microstructure. Multi-name evidence (IVF, AMC, GTM, KOS, VGZ), not one. |
| `MAX_CONCURRENT_POSITIONS` | 3 | **6** | winners are often lower-ranked (AMC/GENI scored below the top), so a cap of 3 starves them; but uncapped sprawled to 17 (~$12.7k). 6 ≈ $4.5k exposure. |
| `MONITOR_GRACE_SECONDS` | — | **20** | new: ignore a "missing" position for 20s after entry so portfolio-feed lag isn't booked as a phantom +0.00 exit (which orphaned real positions). |

Deliberately **left unchanged** to avoid overfitting:
- `MIN_SHARES = 5` — already the correct $150 high-price guard; the issue was the
  deployed config not enforcing it.
- `MIN_SCORE = 0.5` — the composite score does **not** discriminate winners from
  losers (SDOT scored 0.99 and lost −8.64; AMC scored 0.58 and won +40), so tuning
  it would just clip winners. Left as-is.
- `TRAILING_PCT = 3.0` / `PROFIT_TRIGGER_PCT = 0.015` — the 3% trail captured the
  IVF/AMC/SNXX runners well; don't tighten.

## Follow-ups (not done here)
- **Anti-chase guard:** SDOT failed to fill ~10× at ~$14.10, then filled at the
  **$21.61 blow-off top** and lost. A short cooldown after a failed/`Inactive` fill
  would stop re-chasing a runaway name (and cut the late-day "Inactive" churn).
- **Score formula:** the VWAP-distance term rewards *extended* names (it ranked the
  SDOT top-tick highest). Worth revisiting, but out of scope for a no-overfit tune.

Verified by `top_trade_rate_tuning_test.py` (price band + grace behavior).
