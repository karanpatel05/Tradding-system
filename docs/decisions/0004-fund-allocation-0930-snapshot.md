# ADR-0004: Size live strategies from a 09:30 ET fund snapshot

Status: Accepted · Date: 2026-12-03 (merged) · Source: PR #35
Spec: `docs/superpowers/specs/2026-12-02-fund-allocation-design.md`

## Context

Strategies used to size from fixed settings: the SPY fly from a starting equity and
capital per fly, QQQ from a fixed contract count (#31). The user wants each strategy to
size from a share of the real Alpaca account equity. The size must stay stable within a
day, so a mid-day equity move never changes a size already in use.

## Decision

- The **Allocation** tab stores one percentage for each listed (non-archived) strategy,
  which today means XSP and QQQ. The total must be exactly 100%. Until the first save it
  defaults to an even split, 50/50.
- At **09:30 ET** on each trading day, `run_snapshot_scheduler` reads Alpaca equity once
  and freezes:
  - `fund = equity × percent`;
  - `position = floor(fund / UNIT_CAPITAL)`, where XSP is $3,000 per fly and QQQ is
    $1,000 per spread. A positive fund below one unit sizes 1 (the minimum rule). XSP
    was $5,000 per fly until the user changed it on 2026-12-22.

  The write is a get-or-create, unique per day. A page view never creates one.
- Strategies size only from that snapshot (`fund_sizing(key, day)`). A saved change
  applies from the next morning's snapshot.
- If equity can't be read, no snapshot is written. The strategy retries inside its entry
  window, then skips the day with an alert. It never guesses a size.
- The fly keeps its max-loss, buying-power and daily-loss checks, which can only lower
  the size. QQQ has no contract cap.

## Consequences

- Sizes scale with the account. At about $100k and 50/50, that is roughly 10 XSP flies
  and 50 QQQ spreads, so the daily-loss halt scales too. A deploy that changes sizing
  needs the user to confirm the resulting sizes first.
- `QQQ_SPREAD_MAX_CONTRACTS`, `XSP_FLY_STARTING_EQUITY` and `XSP_FLY_CAPITAL_PER_FLY` are
  only fallbacks for tests and replays.
- A new live strategy must add its `UNIT_CAPITAL` and unit label, a hotspot owned by
  BACKEND.

## Where in the code

- `backend/app/services/fund_allocation.py`, `routers/allocation.py`;
- `db/models.py` (`fund_allocations`, `fund_snapshots`);
- `frontend/src/components/AllocationTab.jsx`;
- each strategy's `fund_fn` wiring.
