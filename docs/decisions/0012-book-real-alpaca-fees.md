# ADR-0012: Book Alpaca's real fees, reconciled the next day

Status: **Approved, not built.** The user decided on 2026-12-08 ("Book real fees"),
relayed by the PM. BACKEND builds it. This ADR is the ARCHITECT's design check.
Date: 2026-12-08 · Base: `origin/main` 0e76657

## Context

The app estimates fees today; it never books what Alpaca actually charged.

- **XSP:** the runner books `fees_per_contract × qty` on every fill (`IronFlyParams`,
  default $1.00), and the session's `realized_pnl` is net of that.
- **QQQ:** the runner books no fees at all (`qqq_credit_spread/expiry.py`: "the runner
  books no fees").
- **Backtests:** they use Alpaca's published schedule (`services/alpaca_option_costs.py`).

Alpaca posts the real regulatory and clearing fees as non-trade **account activities**.
Like expiry evidence, paper activities can arrive the next day.

## Decision

1. **Same day: better estimates.** Per contract per fill: XSP $0.61, QQQ $0.04. These
   replace XSP's $1.00 and QQQ's $0, and stay marked as an estimate on the session.
2. **Next day: reconcile to Alpaca's FEE activities.**
   - A read-only activities reader (GET `/v2/account/activities`, shared with
     `expiry_evidence`) runs at startup and on a schedule, like the expiry monitors.
     It writes nothing to Alpaca.
   - Each session's estimated fees are replaced with the attributed real total. The
     session is marked `fees_reconciled` and its `realized_pnl` is recomputed.
   - A read-only endpoint shows the fee activities and their attribution.
3. **Attribution to strategies.** The account is shared, so fees are attributed only to
   the app's own fills:
   - **Preferred:** where a FEE activity carries an order id or symbol, attribute it
     through the app's tagged orders (`tsys-` client ids, then strategy and session).
   - **Otherwise:** split a day's FEE total pro rata by the contracts each strategy
     session filled that day, from the app ledger. Any fee the app's fills can't
     explain stays **unattributed** and is shown, never pushed onto a strategy.
   - **BACKEND verifies first,** on paper, which fields Alpaca's option FEE activities
     carry (order id, symbol, a date only). The attribution rule follows from that.
     This is unverified today.
4. **Idempotency.**
   - Store each booked fee activity by its Alpaca activity id (unique) with its
     strategy, session and amount.
   - A session's real fees are the **sum of its linked activities**, recomputed from
     the stored rows, never added on top of what's there. A re-run, a restart, or an
     activity seen twice changes nothing.
   - A late activity for an already-reconciled session updates the sum and keeps the
     flag.
   - Writes are compare-and-set on the session row, like the expiry booking, so
     reconciliation can't race the runner's own updates.

## Consequences

- **`realized_pnl` changes the next day.** The P&L views, journal, strategy summary and
  any cached totals must treat a session's P&L as provisional until it is
  `fees_reconciled`, and show that state.
- **Live sizing is unaffected.** XSP and QQQ size from the 09:30 fund snapshot of
  Alpaca's equity (ADR-0004), which already includes the real fees.
  `starting_equity + realized` (`IronFlyStrategy._equity`) is only the fallback when
  no snapshot source is injected (tests, replays), so the next-day change touches that
  fallback alone.
- **The same-day daily-loss halt uses the estimate.** XSP's daily-loss check reads that
  session's `realized_pnl`, with estimated fees. A halt decision is not revisited after
  reconciliation; the estimate is close enough to make that acceptable.
- **The fee estimate must never be counted twice.** On reconciliation the estimate is
  replaced, not kept alongside the real fees.
- **Backtests keep the published schedule.** Live and backtest results differ by the
  real fees.

## Ownership

- BACKEND: the activities reader, the fee store (a new table, so a hotspot in
  `db/models.py`), the reconciler and the endpoint.
- The strategy owners review the changes to their session rows: XSP for
  `xsp_fly_sessions`, QQQ LIVE for `qqq_spread_sessions`.
- QA: tests for idempotency (the same activity twice, a restart, a late activity),
  attribution (shared account, unattributed remainder) and estimate replacement (no
  double count).
