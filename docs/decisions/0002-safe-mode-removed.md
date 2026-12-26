# ADR-0002: App-wide SAFE_MODE removed

> **Changed by [ADR-0029](0029-remove-order-routing-switch.md)** (approved 2026-12-26, not built):
> the order-routing switch is being removed, so Kill becomes the only global stop.

Status: Accepted · Date: 2026-11-30 · Source: commit c1d121a (pushed directly to `main`)

## Context

`engine/safe_mode.py` kept an engine-wide flag in the database. These events set it:

- a startup reconciliation mismatch;
- an order in an unknown state, for example XSP's `_fatal`;
- related escalations.

While the flag was on:

- every order that opened or added exposure was blocked until a person cleared it from
  the UI (a banner and a resume route);
- closing orders still went out, but each was capped at the app's own opposite-side
  quantity.

One side effect: a fault in one strategy, such as an XSP entry interrupted by a restart,
also blocked the other strategy, QQQ.

The commit has no message body. The user confirmed afterwards that the removal was
deliberate. No further rationale was recorded, and none is assumed here.

## Decision

Remove SAFE_MODE completely. Commit c1d121a removed:

- the flag module;
- the opening-order block and the closing-quantity cap in `broker/orders.py`;
- the SAFE_MODE escalation in recovery, the worker and the strategy runners;
- the resume endpoint, the UI banner and the toolbar state.

## Consequences

- Recovery mismatches and unexpected order states are now recorded in the journal and
  the log by `send_alert`. They **do not block trading**. Each strategy keeps its own
  entry checks and halts:
  - the fly's daily-loss halt flags;
  - the QQQ entry guards.
- No global stop exists other than the kill switch and `ENABLE_LIVE_ORDERS`.
  Monitoring (TRADING MONITOR) has to catch a reconciliation alert, because nothing
  stops trading on its own.
- Reviews must not flag the removal as a defect. Bringing back a global block is a new
  decision for the user.

## Where in the code

- `backend/app/engine/recovery.py`: `_report_discrepancies` alerts only;
- `backend/app/broker/orders.py`;
- `backend/app/services/alerts.py`.
