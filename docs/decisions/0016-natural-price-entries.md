# ADR-0016: Entries at the fresh natural price (XSP and QQQ)

Status: **Accepted** (#124 for QQQ, #126 for XSP; this ADR in #125). Live on 6386275 since
2026-12-10 12:46 ET, a mid-session restart at the user's override; SYSTEM MAINTAINENCE
reports both strategies on entry basis "natural" (QQQ stub guard 0.05 / 10 s; XSP
`entry_min_credit` unset, raise-only). **The floor is superseded by
[ADR-0017](0017-natural-entries-no-floor.md)** for XSP (#136) and, once its PR merges,
for QQQ (2026-12-15: no floor; the stub check holds and never
skips); the rest of this ADR stands. · Date: 2026-12-10 · Source: the user's decision, relayed by the
PM · Supersedes: the **entry** part of ADR-0010's "Final rule" and ADR-0011's entry
pricing. Closes, stops and emergency exits in those ADRs are unchanged.

## Context

ADR-0010's final rule (2026-12-08) rested both entries at the **exact fresh mid** until
filled or 15:00 ET. A limit at the mid fills only when someone takes it:

- **XSP:** in Alpaca's records, no first try at the mid ever filled. At the signal the
  natural was 0.03–0.13 below the mid on the 10-fly days (8.5¢ on average) and 0.18 on
  the 1-lot 11-25 (`xsp-fill-and-stop-analysis-2026-12-08.md` in the team's shared notes,
  and #126's table). On 2026-12-10 the exact-mid entry filled after 54 s and 28
  refreshes.
- **QQQ:** mid − natural was 0.01–0.03 over 10 sessions, a mean of 0.0205: about $2 a
  spread, or about $107 a day at 52 spreads (`qqq-fill-pricing-2026-12-08.md`).

On 2026-12-10 the QQQ entry's exact-mid chase took 6 min 53 s and 98 orders: the mid
fell from 0.51 to 0.41, the orders followed it down, and the fill came at 0.42 against a
natural of 0.49 at the signal, about −$378 on 54 spreads (QQQ LIVE, PR #124).

ADR-0010 kept the immediately fillable prices "on the decision sheet" in case the mid
rule fell short of the sub-second goal. The user had earlier declined them: QQQ's
natural-credit entry, and XSP's natural − 0.05. On 2026-12-10 the user reversed that:
"go with option a, natural price with both strategies", first with the floor at
the strategy's minimum credit. The same day the user set the floor for both strategies
at the natural credit at the signal (QQQ keeping 0.02 as the absolute minimum), and
parked ADR-0015.

## Decision

### Entry price

- **The limit is the fresh natural credit:**
  - **QQQ:** short bid − long ask;
  - **XSP:** the two short bids − the two long asks, sent as one complete 4-leg iron-fly
    order (ADR-0011's complete-fly rule is unchanged).

  The natural is **rounded down** to the cent: a no-op for penny quotes, and it never
  asks for more than the touch gives.
- **Floor: the natural credit at the signal** (the user's choice, relayed by the PM on
  2026-12-10, for both strategies). The entry never sends a limit below it, so a fill
  can't carry more risk than the maximum loss taken at the signal. When the fresh natural
  is below the floor, the order **rests at the floor** (a working limit) until filled or
  15:00 ET.
  - **XSP (#126):** the floor is the natural at the 09:45 signal (short bids − long
    asks), the same credit the sizing's max loss per fly uses, **rounded up** to the cent
    so it is never below the signal's natural. Each try is max(fresh natural rounded
    down, floor). (QQQ rounds its floor down; with penny quotes both are no-ops.) A line is logged when the entry starts and
    stops resting at the floor, and such tries carry a "[held at the floor]" tag.
    `entry_price_basis = "natural"` is the default; `"mid"` restores the exact-mid rule
    for rollback. `entry_min_credit` (default `None`) may only **raise** the floor:
    floor = max(signal natural, `entry_min_credit`), never below the signal's natural,
    which keeps the user's max-loss intent (decided by the PM on 2026-12-10; in #126
    since 04e0838, with a test that a setting below the signal's natural never lowers
    the limit).
  - **QQQ:** the floor is the natural at the 10:30 signal, and `qqq_spread_min_credit`
    (0.02) stays the absolute minimum: limit = max(fresh natural, signal natural, 0.02).
    This answers CODE REVIEWER's question on #124 (is 0.02 alone enough?). A missing bid
    or ask at the signal skips the day as a missing quote. In #124:
    - the floor is the signal's natural rounded down to the cent, fixed at the signal
      (`entry_floor` in the session data); each try is max(live natural rounded down,
      floor) and logs its `floor`;
    - a missing natural mid-session keeps the resting order at its last limit;
    - `entry_price = "natural"` is the default; `"mid"` restores the exact-mid rule for
      rollback and ignores the floor.
- **Stub guard at the signal (the user, 2026-12-10, both strategies).** A stub book at
  the signal would set a floor of a few cents that then bounds nothing (QQQ LIVE raised
  it). So at the entry signal the natural must be within a threshold of the mid:
  - **QQQ:** mid − natural ≤ 0.05;
  - **XSP (#126):** mid − natural ≤ 0.20 (`entry_max_natural_gap`). That's above every
    gap on record (0.03–0.13 on the 10-fly days, 0.18 on the 1-lot 11-25) and under the
    0.30 that four legs each just inside `max_leg_spread` (0.15) could reach; a single
    stubbed leg is already refused by `max_leg_spread`. The wait is
    `entry_stub_wait_seconds` (10), the alert `xsp_fly_entry_stub`, and the guard
    applies only to the natural basis.

  If the gap is wider, the app re-reads every second for about 10 s; if it persists, it
  **skips the day** with an alert and no order. In QQQ's #124 the skip reason is
  `no_trade:stub_quote_at_signal`, and a stub that clears within the 10 s enters at the
  real natural, which then becomes the floor. QQQ's gap and wait are settings:
  `stub_gap` (0.05; 0 < x ≤ 0.5) and `stub_wait_seconds` (10; 0–30).

  This is the one skip this ADR adds to ADR-0010's "no skipped days": it applies only at
  the signal, before any order. Once the floor is set, the entry works until filled or
  15:00 as above.

### Unchanged from ADR-0010's final rule

- **Rhythm and the resend guard:** read the quotes and the order every 1 s; cancel,
  confirm and resend only when the limit moves by at least 1¢, and for QQQ at most every
  3 s. A 429 backs off and is never an order outcome. One order at a time, remainder only.
- **No PATCH** (ADR-0010 condition 4). ADR-0015 (replace for XSP entry combos) is
  **parked** (the user, 2026-12-10): not pursued, revisited only if natural entries
  still need many resends.
- **Quantity and deadline:** the same quantity as sized at the signal, no re-cut, until
  filled or 15:00 ET (half days: the 12:50 close). No skipped day for an unfilled entry.
- **Quote guards on every send** (they differ by strategy):
  - **XSP:** freshness, `max_leg_spread` (0.15 a leg) and the stub-quote checks;
    `entry_max_drift` stays off.
  - **QQQ:** only the feed's freshness check (`option_quotes` `max_age`). There is no
    per-leg width limit and no stub check. The signal-natural floor bounds later tries:
    a wide book after the signal can't fill below the signal's natural. The signal's own
    natural must pass the stub guard (within 0.05 of the mid) before it becomes the
    floor; later tries have no width check.
- **A restart mid-entry** cancels the working order and never re-enters that day.
- **Strikes are fixed at the signal.**

### Not changed by this ADR

- **QQQ close:** the fresh mid from 15:50, capped at $1.00, with the 15:55 takeable last
  resort. Alpaca's 15:45 liquidation stays accepted.
- **XSP stops:** the broker stop-limit at the level − 0.10 (ADR-0006), and the app's
  backstop close at the fresh mid with no cap (ADR-0011).
- **Emergency exits** (kill switch, daily-loss flatten, pre-close flatten) stay
  marketable.
- **XSP's unpaired-leg completion** is unchanged (XSP confirmed, 2026-12-10): the fresh
  mid for 5 tries, then the takeable price for up to 60 s, then unwind the excess and
  halt. It runs only on the legged path for executors without combos; live Alpaca always
  enters with the 4-leg combo.

### Top-of-book size

- **Logging (log only; no decision uses it):** the Tastytrade streamer records
  `bid_size` and `ask_size` at the touch with every quote (ADR-0010 task 1).
  - **QQQ (#124):** each try's leg book, with sizes, goes into `entry_order.tries` and
    the latency recorder's order context, so `GET /api/orders/latency` reports
    `depth_short`: the legs whose displayed size (the bid for a leg sold, the ask for a
    leg bought) was below the order quantity (`backend/app/broker/latency.py`).
  - **XSP (#126):** the feed's quotes now carry the sizes, and one "entry try" journal
    line per order sent records the limit, natural, mid, floor and every leg's bid and
    ask with sizes. XSP's combo orders don't pass leg context to the latency recorder,
    so `depth_short` stays empty for XSP.
- **Paper fills ignore displayed size.** Alpaca's paper simulator fills a marketable
  order for its full quantity at the touch, whatever size is displayed. On paper a
  natural-price entry should therefore fill at once and in full. That overstates how a
  real account would fill: at 50+ QQQ spreads or 10+ XSP flies, the touch often shows
  less size than the order, and the rest would fill only at a worse price or later. Fill
  speed and fill rate measured on paper are an upper bound, not a forecast for real money.

## Consequences

- **Fills become immediate (on paper).** A limit at the natural is marketable when it is
  sent, so the sub-second goal of ADR-0010 is now reachable for entries; it is still
  measured, not assumed. Resends become rare: one happens only when the touch moves
  before the order fills.
- **Each entry gives up the half-spreads.** Against the mid, the cost is mid − natural:
  - **QQQ:** about 0.02 a spread (about $2), roughly $100 a day at 52 spreads;
  - **XSP:** about 0.085 a fly on average ($8.50), roughly $85 a day at 10 flies.

  Those figures are from the signal quotes. Against what was actually booked the gap is
  smaller: recent XSP fills averaged about 0.035 above the signal's natural, so a fill
  at the natural is about 0.03–0.05 a fly less credit, roughly $30–50 a day at 10 flies
  (#126). Alpaca sometimes fills better than the limit.
- **Max loss.**
  - **XSP:** the maximum loss is sized from the natural credit at the signal
    (`iron_fly/runner.py`, `max_loss_per_fly(..., nat_c, ...)`), and the floor is that
    same credit. A fill can therefore never carry more risk than the sizing allowed. This
    **removes, for XSP, the late-fill risk ADR-0010 accepted** (a credit that shrinks over
    the hours).
  - **QQQ:** the maximum loss is (width − credit) × qty × 100. Against the mid, a natural
    fill raises it by (mid − natural) × qty × 100. The signal-natural floor caps it at
    (width − signal natural) × qty × 100, so a later fill can't add risk either: this
    **removes ADR-0010's accepted late-fill risk for QQQ too**.
- **Either strategy may not fill on a day the market moves against it.** If the natural
  drops below its signal value and stays there, the order rests at the floor until 15:00
  and the day ends without a position (or with only what filled). That is the price of
  never exceeding the maximum loss taken at the signal.
- **QQQ's stand-down check** at the signal stays on the **mid** credit against
  `min_credit` (#124 keeps it, deliberately). A day whose mid is at least 0.02 enters
  even when its natural is lower; its floor is then 0.02 and the order rests there until
  the book improves or 15:00. At a $1-wide spread with a credit near 0.50 this is rare.
- **Request budget.** The natural moves a full tick whenever one leg's touch moves (the
  mid moves half as much), so the 1¢ guard can fire more often while an order rests. A
  marketable order rarely rests, so overall traffic should fall. The QQQ 3 s minimum and
  the 429 backoff still bound it.
- **ADR-0015 (PATCH for XSP entry resends) is parked.** With marketable entries resends
  should be rare, so the time a replace would save is small. The user parked it on
  2026-12-10, to revisit only if natural entries still need many resends.
- **The backtest matches better.** The XSP full backtest already prices entries at the
  natural (`xsp-fill-and-stop-analysis-2026-12-08.md`).

## Where in the code

- **QQQ (#124):** `backend/app/strategies/qqq_credit_spread/logic.py`
  (`natural_credit`, `natural_entry_limit`), `runner.py` (the signal floor, the stub
  guard, per-try leg book), `params.py` (`entry_price`, `stub_gap`,
  `stub_wait_seconds`), `feed.py`; tests in `backend/tests/test_qqq_natural_entry.py`.
- **XSP (#126):** `backend/app/strategies/iron_fly/runner.py` (the floor, the stub guard,
  entry-try journal lines), `params.py` (`entry_price_basis`, `entry_min_credit`,
  `entry_max_natural_gap`, `entry_stub_wait_seconds`), `feed.py` (quote sizes);
  `logic.combo_credits` already returned the natural. Tests in
  `backend/tests/test_fly_natural_entry.py`.
- QQQ LIVE and XSP own these files.
