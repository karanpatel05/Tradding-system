# XSP 0DTE iron fly: full backtest on Alpaca option data

Period: 2023-12-04 to 2026-12-02 (752 trading days in your XSP file). Generated 2026-12-03.

## Bottom line

- **About breakeven at realistic costs.** With a $0.05 bid/ask spread per leg, Alpaca's fees (~$0.55 per contract) and stops tested on 1-minute bars, 1 fly made +$87 over 594 traded days (+$0.15 a day), win rate 63.0%, max drawdown −$5,409.
- **How a stop is detected moves the result as much as the spread does.** At the same $0.05 spread and fees, the answer ranges from +$87 (1-minute bars, stop on the first touch, the closest match to the live 1-second check) to +$4,148 if the touch must hold into the next minute, and +$2,510 on 5-minute bars. The 5-minute version misses jumps between minutes and fills them too kindly.
- **Spread is the other swing.** 1-minute stops, $0.55 fees: +$7,697 at $0.00, +$87 at $0.05, −$8,171 at $0.10.
- **A $5,000 account wouldn't have survived.** Sized at 1 fly per $5,000 (at least 1 while equity covers the day's max loss), it was down to $818 by 2024-12-02, the first day it couldn't cover a fly. Its low was $127 on 2025-03-04. It sat out 296 days in all and ended at $245.
- **By year (headline):** 2024 −$3,850 on 140 days; 2025 +$2,456 on 227 days; 2026 +$1,480 on 227 days. 2024 is the weak year; 2025 and 2026 were positive.
- **Stops fire almost every day:** short call on 63.6% of days, short put on 63.0%; only 10 days had no stop, 168 had both.

## How it was tested

- **Underlying:** your IBKR XSP 5-minute file. Its timestamps are US/Central (first bar 08:30 = 09:30 ET, last bar 14:55 = 15:55 ET), converted to ET.
- **Entry 09:45 ET:** spot = the open of the 09:45 ET bar. Body = nearest $1 strike (x.50 rounds up). Sell the body call and put; buy the call 10 above and the put 10 below.
- **Option prices:** Alpaca XSP 0DTE **trade** bars (5-minute for entry, 1-minute for stops). Trades aren't quotes, so each print is treated as the mid with a flat bid/ask width per leg (bid = print − width/2, ask = print + width/2).
- **Entry fill:** the combo fills at the natural (shorts at the bid, wings at the ask), where the live mid-start, $0.05-step ladder ends up at these widths. Entry print = the first trade at or after 09:45, or a leg's last trade from up to 15 minutes earlier when it didn't trade between 09:45 and 09:50.
- **Stops:** 1.5× each short's entry fill, on the ask. Checked only on bars where that short traded (no fresh data, no stop). A stop fires when a bar's high + width/2 reaches the level and fills at the level, or at the bar's open + width/2 when it opens through (a gap). Wings are never stopped; no profit target.
- **Exit:** everything else is cash-settled at intrinsic against the official XSP settlement (SPX close / 10) on 584 days, or the IBKR 15:55 bar close on the 10 recent days without it.
- **Skips:** early-close days (< 240 minutes from 09:45 to the close) and an implausible entry credit are rule skips. Days without option data, or without a usable entry print for any leg, are data gaps.
- **Fees:** Alpaca Brokerage Fee Schedule (revised 2026-11-17): $0 commission, $0.50 index-option fee, ORF $0.015, OCC $0.025, Cboe XSP $0 under 10 contracts ($0.07 from 10), CAT and SEC fees under a cent: about $0.55 per contract per fill. Charged on the 4 entry legs and each stop close; cash settlement is free. The $1.00 rows match the earlier replays.

## Results grid (1 fly)

| Test | Spread/leg | Fee/contract | Days | Total P&L | Avg/day | Win rate | Profit factor | Max DD | $5k ends at |
|---|---|---|---|---|---|---|---|---|---|
| ≤15 min carry, 1-min stops | $0.00 | $0.55 | 594 | +$7,697 | +$13 | 66.2% | 1.253 | −$2,936 | $14,303 |
| ≤15 min carry, 1-min stops | $0.00 | $1.00 | 594 | +$6,300 | +$11 | 65.7% | 1.204 | −$3,342 | $12,154 |
| **≤15 min carry, 1-min stops** | $0.05 | $0.55 | 594 | **+$87** | +$0 | 63.0% | 1.003 | −$5,409 | $245 |
| ≤15 min carry, 1-min stops | $0.05 | $1.00 | 594 | −$1,321 | −$2 | 62.3% | 0.962 | −$5,858 | $84 |
| ≤15 min carry, 1-min stops | $0.10 | $0.55 | 594 | −$8,171 | −$14 | 58.2% | 0.788 | −$11,863 | $61 |
| ≤15 min carry, 1-min stops | $0.10 | $1.00 | 594 | −$9,592 | −$16 | 56.2% | 0.756 | −$13,235 | $-17 |
| ≤15 min carry, 5-min stops | $0.00 | $0.55 | 594 | +$9,964 | +$17 | 67.7% | 1.338 | −$1,887 | $15,912 |
| ≤15 min carry, 5-min stops | $0.00 | $1.00 | 594 | +$8,568 | +$14 | 67.2% | 1.286 | −$2,293 | $14,520 |
| ≤15 min carry, 5-min stops | $0.05 | $0.55 | 594 | +$2,510 | +$4 | 64.1% | 1.077 | −$4,476 | $7,510 |
| ≤15 min carry, 5-min stops | $0.05 | $1.00 | 594 | +$1,102 | +$2 | 63.6% | 1.033 | −$5,328 | $5,758 |
| ≤15 min carry, 5-min stops | $0.10 | $0.55 | 594 | −$5,747 | −$10 | 59.4% | 0.846 | −$10,534 | $106 |
| ≤15 min carry, 5-min stops | $0.10 | $1.00 | 594 | −$7,168 | −$12 | 58.1% | 0.811 | −$11,396 | $43 |
| 09:45 trade only, 1-min stops | $0.00 | $0.55 | 367 | +$6,337 | +$17 | 65.1% | 1.299 | −$2,964 | $12,205 |
| 09:45 trade only, 1-min stops | $0.00 | $1.00 | 367 | +$5,470 | +$15 | 64.8% | 1.254 | −$3,537 | $10,404 |
| 09:45 trade only, 1-min stops | $0.05 | $0.55 | 367 | +$1,831 | +$5 | 62.1% | 1.078 | −$6,130 | $6,831 |
| 09:45 trade only, 1-min stops | $0.05 | $1.00 | 367 | +$958 | +$3 | 61.3% | 1.04 | −$6,720 | $5,958 |
| 09:45 trade only, 1-min stops | $0.10 | $0.55 | 367 | −$3,530 | −$10 | 57.5% | 0.867 | −$10,029 | $334 |
| 09:45 trade only, 1-min stops | $0.10 | $1.00 | 367 | −$4,411 | −$12 | 55.0% | 0.837 | −$10,625 | $52 |

Optimistic bounds ($0.05, $0.55 fees): requiring the touch to hold into the next minute gives +$4,148; into the next 5-minute bar gives +$13,664. The live stop confirms within about a second, so the headline uses the first touch.

## By year (headline)

| Year | Days in file | Traded | P&L | Avg/day | Win rate | Call stop rate | Put stop rate | Max DD |
|---|---|---|---|---|---|---|---|---|
| 2023 | 19 | 0 | +$0 | — | — | — | — | +$0 |
| 2024 | 252 | 140 | −$3,850 | −$28 | 53.6% | 65.7% | 62.1% | −$4,234 |
| 2025 | 250 | 227 | +$2,456 | +$11 | 63.9% | 63.4% | 62.6% | −$3,145 |
| 2026 | 231 | 227 | +$1,480 | +$7 | 67.8% | 62.6% | 63.9% | −$3,180 |
| **Total** | 752 | 594 | **+$87** | +$0 | 63.0% | 63.6% | 63.0% | −$5,409 |

Average win +$91, average loss −$154, best day +$3,138, median day +$28. Average entry credit $3.04 on 10-point wings. 2023 has no option data.

## Stops by hour (headline)

| Hour (ET) | Short call stops | Short put stops |
|---|---|---|
| 09:45–10:00 | 101 | 126 |
| 10:00–11:00 | 165 | 169 |
| 11:00–12:00 | 39 | 28 |
| 12:00–13:00 | 29 | 16 |
| 13:00–14:00 | 14 | 17 |
| 14:00–15:00 | 17 | 11 |
| 15:00–16:00 | 13 | 7 |

## Worst days (headline)

| Date | P&L | Body | Settlement | Entry credit | Stops |
|---|---|---|---|---|---|
| 2025-04-04 | −$502 | 522 | 507.41 | $5.80 | call, put |
| 2025-03-05 | −$492 | 580 | 584.26 | $5.34 | call, put |
| 2026-02-13 | −$447 | 682 | 683.62 | $5.05 | call, put |
| 2025-03-04 | −$426 | 579 | 577.81 | $5.18 | call, put |
| 2026-03-03 | −$409 | 675 | 681.66 | $4.98 | call, put |
| 2024-08-21 | −$393 | 561 | 562.09 | $2.65 | call, put |
| 2026-03-23 | −$351 | 661 | 658.10 | $4.63 | call, put |
| 2024-05-02 | −$331 | 504 | 506.42 | $2.83 | call, put |
| 2025-04-11 | −$328 | 527 | 536.34 | $7.17 | call |
| 2026-11-06 | −$317 | 741 | 737.69 | $5.17 | call |

The worst days are whipsaws: one short stops on the first move, then the other stops on the reversal. With stops, a day can lose more than the fly's nominal maximum loss.

## Skipped days

- **Data gaps: 150.** 65 days have no Alpaca XSP option data (its history starts in March 2024). 85 days had a leg with no trade within 15 minutes of 09:45, mostly the call wing (short call 2, short put 2, long call 81, long put 10).
- **Rule skips: 8.** implausible mid credit -3.28 (1), early close 13:00 ET (7).
- Requiring a trade between 09:45 and 09:50 for every leg leaves 367 days (+$1,831 at $0.05 / $0.55); see the grid.

## Reconciliation with the earlier replays

Compared like for like: 5-minute stops and $1.00 fees, as the earlier replays used.

- **Earlier Alpaca replay** (2024-03-07 to 2026-11-20): −$216 at $0.05 and −$7,806 at $0.10. This backtest on the same window: +$291 and −$7,942. 582 days traded in both.
  - The earlier replay picked strikes from SPY scaled to XSP; this one uses the real XSP spot. The body differs on 85 days (+$419 of the difference at $0.05).
  - 13 days the earlier replay traded are data gaps here: it carried a leg's last trade forward with no time limit, this backtest allows 15 minutes (those days were −$540 in the earlier replay).
  - On days with the same body, stops differ on 7 days (the earlier replay walked prices through each bar; this one tests the bar high).
  - Settlement and entry credits on the same strikes match.
- **Earlier Tastytrade replay** (64 days, $0.05): +$2,169 there vs +$2,078 here; the difference comes from 3 days with different stops.
- **Why the headline is lower than both:** 1-minute stop bars (+$1,102 → −$1,321 at $0.05 / $1.00 over the full period).

## Limits of this test

- **Trades, not quotes.** The spread is modeled, not observed. Adding half the width to a high print that was itself at the ask overstates the ask, so stops may be slightly too frequent and the spread rows too harsh.
- **Bars, not ticks.** The live stop confirms within about 1 second; a 1-minute high stands in for that. A stop fill at the level assumes the ask could be bought there.
- **Stale prints.** The headline lets an entry print be up to 15 minutes old (the 09:45-only rows don't).
- **No broker-side stop offset.** The stop is modeled at 1.5× (the PR #36 rule), not the SPY broker stop's $0.10-early trigger.
- **Fees** follow Alpaca's current schedule; the XSP exchange fee rises to $0.07 per contract at 10+ contracts.

## Files

- Per-day CSV (headline): `/Users/karanpatel/Tradding-system/backend/data_cache/xsp_full_bt/xsp_full_backtest_days.csv`
- Page summary (JSON): `/Users/karanpatel/Tradding-system/backend/data_cache/xsp_full_bt/summary.json`
- All runs (each variant's per-day CSVs and equity curves): `/Users/karanpatel/Tradding-system/.claude/worktrees/xsp-full-backtest/backend/data_cache/xsp_full_bt`
- Code: `backend/scripts/xsp_full_bt_data.py` (data), `xsp_full_bt.py` (backtest), `xsp_full_bt_reconcile.py`, `xsp_full_bt_report.py`.
