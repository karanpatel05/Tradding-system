# ADR-0021: A short price-improvement step before the natural, for XSP and QQQ entries

Status: **Accepted** (#149 for QQQ, checked at 8992cbb; #150 for XSP, checked at 8d6abe8),
live on 285a731 since 2026-12-16 22:02 ET (SYSTEM MAINTAINENCE's restart, relayed by the
PM). · Date:
2026-12-15 · Source: the user's decision, relayed by the PM · Amends: ADR-0017's entry
price (the first seconds of each entry). Everything else in ADR-0017, ADR-0018 and
ADR-0019 is unchanged.

## Context

Under ADR-0017 every entry try is priced at the live natural credit. That gives up the
whole gap between the mid and the natural: about 8.5¢ a fly for XSP on the 10-fly days and
about 2¢ a spread for QQQ (ADR-0016). The user approved a short attempt to collect part of
that gap before falling back to the natural.

## Decision

- **XSP (a 15 s walk):** the first limit is the natural plus half the mid − natural gap
  (`entry_walk_fraction` 0.5). It steps down toward the natural and reaches it by
  `entry_walk_seconds` (15 s); from then on, ADR-0017's natural pricing applies. Setting
  either value to 0 turns the walk off.
  - As built in #150 (settings `XSP_FLY_ENTRY_WALK_FRACTION` 0.5, validated in [0, 1), and
    `XSP_FLY_ENTRY_WALK_SECONDS` 15, finite and ≤ 60; the walk runs only on the natural
    basis): the walk clock starts at the first order sent on
    the current fly, and the walk is linear in time and re-evaluated on every 1 s try against the
    **live** book. limit = round_down(live natural, cent) + round_down(0.5 × live gap ×
    max(0, 1 − t/15), cent); both parts round toward the natural. The 1¢ resend rule makes
    it move in cent steps, with at most one cancel and resend per cent. From t = 15 s it
    equals the natural rule. An `entry_min_credit`, if set, still raises it.
- **QQQ (one step):** the first limit is the natural + 1¢, **only if that is strictly below
  the mid**, for one 3 s window (one replace cycle); then the natural.
  - As built in #149: the first entry order goes at min(natural + `improve_cents`, the
    highest cent strictly below the mid), and only when that is above the natural; the
    first 3 s replace goes to the natural. `QQQ_SPREAD_IMPROVE_CENTS` (default 1; 0 is off;
    validated 0–2). It runs only after the clean-read gate, not on the `"mid"` rollback,
    and the day records `data.entry_improvement`.
  - **A partial fill on the step's order:** the remainder rests at natural + 1¢ until the
    first replace, 3 s after the send (`min_replace_seconds`). That replace cancels
    (confirmed), books the partial at its own price and resends only the remainder at the
    fresh natural. If the natural has risen to the limit or above within the 3 s, nothing
    is replaced.
  - **Logging:** each try in `entry_order.tries[]` keeps its limit, mid and natural (try 0
    is the step). `data.entry_improvement` = {attempted, cents, limit, natural, mid,
    filled_in_window, first_order_age_s, fill, vs_natural, vs_natural_dollars}, plus one
    journal line. It describes the first **transmitted** try: if the improved first submit
    is refused (a 429) and re-priced to the natural, it records `attempted: false` with
    the natural limit. `filled_in_window` is true only when that first order filled
    completely; a partial counts as not, and `vs_natural` uses the blended fill price.
  - **The fallback credit** (`limit_credit`, booked when a fill has no price or after a
    restart mid-entry) is the **natural** limit, never the improved one, so a fallback can
    only understate the credit.
- **When it starts:** after any signal-time wait has cleared (the stub, data, bars or
  low-credit waits of ADR-0017). The walk never delays or replaces a wait.
- **XSP: a re-center restarts the walk; a partial fill doesn't** (the user approved XSP's
  proposal). A re-center (ADR-0019) means new strikes and a new book, so the walk starts
  again from natural + ½ gap. A partial fill keeps the same walk clock for the remainder.
  Re-centers are already limited (3 s confirm, 30 s cooldown, a chop alert after the 6th),
  so at most about half of any choppy stretch is spent walking, and a walk only ever asks
  for more credit than the natural: the cost of a restart is delay, not price.
- **XSP logging (#150):**
  - Each order's "entry try" line keeps its limit, the live natural and mid, the body, the
    leg sizes and `stub_held`.
  - Each sent order is stamped **walked** when its limit is above round_down(natural at
    send).
  - One "entry walk" journal line per entry, logged whenever a walked price was sent or a
    fill was booked with the walk on (even with no fill), and never under the `"mid"`
    basis, records:
    - `attempted`: at least one walked price was transmitted (a refused send counts
      nothing);
    - the number of walked orders;
    - per fill, whether it was filled by a walked order (classified by the order, not by
      time), its credit, and `vs_natural` against that order's natural at send (never the
      latest read, which a stub can set);
    - the quantity-weighted improvement.
  - The "combo fill" line gives the time from the signal.
- **Never a skip:** an unfilled walk falls through to the natural and keeps going until
  filled or the entry cutoff, as in ADR-0017.
- **The stub hold still applies on every try:** a stubbed book sends nothing new at any
  point of the walk.
- **Unchanged:** the 1 s re-read and the 1¢ resend guard (QQQ at most every 3 s); one order
  at a time, remainder only, no PATCH; the quantity rules; XSP's re-centering (ADR-0019);
  the cutoffs (ADR-0018); closes, stops and emergency exits.

## Consequences

- **Better credit when the book allows it**, at the cost of up to 15 s (XSP) or 3 s (QQQ)
  of delay on days that don't fill above the natural.
- **On paper, results above the natural depend on Alpaca's simulator.** The 12-15 XSP
  natural rested 12 minutes without filling, so paper may rarely fill a combo above the
  natural; the walk's value has to be measured per day (fill vs the natural and mid at
  the signal), not assumed. QQQ's one-cent step is small and bounded by the mid; paper fills only at the far
  touch, so it understates the step's gain (QQQ LIVE).
- **More requests during the walk:** XSP's limit moves each second, so the 1¢ guard fires
  more often for 15 s; within the existing request budget.

## Where in the code

- **QQQ (#149):** `backend/app/config.py` (`qqq_spread_improve_cents`),
  `qqq_credit_spread/params.py` (`improve_cents`), `runner.py` (`_improve_first`,
  `_note_improvement`); tests in `test_qqq_entry_improvement.py`.
- **XSP (#150):** `backend/app/config.py` (`xsp_fly_entry_walk_fraction`,
  `xsp_fly_entry_walk_seconds`), `iron_fly/params.py`, `runner.py` (the walk inside the
  entry loop, `walk_start` reset on a re-center, the "entry walk" journal line); tests in
  `test_fly_entry_walk.py`.
