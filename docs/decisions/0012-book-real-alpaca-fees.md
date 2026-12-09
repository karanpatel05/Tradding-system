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

Evidence: BACKEND and TRADING MONITOR, `alpaca-fees-2026-12-08.md` in the team's shared
notes.
- Commission is $0.
- **Per-execution FEE rows:** ICF and EPI (XSP only), and OCC (both strategies).
- **End-of-day aggregate rows covering both strategies:** ORF, TAF, REG and CAT.
- FEE rows post **the next day, under the trade date**.

1. **Same day: the estimate stays inside each strategy's own booking.**
   - XSP: `XSP_FLY_FEES_PER_CONTRACT` changes from 1.00 to 0.61 (a config default; XSP
     co-reviews).
   - QQQ: books a 0.04 per contract per fill estimate in its runner, since that's its
     store (QQQ LIVE).
   - Each session carries `fees_status: "estimated"`. The intraday risk checks
     (XSP's daily-loss check) keep using the estimate.
2. **Next day: a separate true-up record, not a rewrite of the session.**
   - A new table, `strategy_fee_actuals`, keyed on (strategy_key, day): estimated,
     actual, the FEE row ids, status and booked_at. A backend reconciler fills it from
     Alpaca's FEE rows once they post. It runs read-only (GET
     `/v2/account/activities`) at startup and on a schedule, like the expiry monitors.
   - **The strategy session rows aren't rewritten.** That keeps XSP's leg-fee-sum
     invariant (runner.py, around line 2116) and avoids races with the runners'
     stale-copy saves.
   - The P&L views (directory today, month and year; the calendar; the journal) show
     `realized_pnl + (estimated − actual)` with a `fees: "estimated" | "actual"` flag.
   - A read-only endpoint, `GET /api/account/activities?date=&types=`, is observer-safe
     and shows no account ids.
3. **Attribution to strategies** (the account is shared, so fees go only to the app's
   own fills):
   - **Per-execution rows (ICF, EPI, OCC):** by order id. The FILL's order matches the
     strategy's `tsys-` client id. Broker-liquidation orders (#52) match by symbol root.
   - **Daily aggregates:** split by that day's app FILLs. ORF by contracts, TAF by
     contracts sold, REG by sale proceeds, CAT by number of trades.
   - **Rows the app's fills can't explain** stay unallocated, are shown, and are logged
     once. They are never guessed onto a strategy.
   - Whether FEE rows carry an order id or symbol is being checked by BACKEND and
     TRADING MONITOR. The per-execution rule assumes they do; if not, those rows fall
     back to the daily split.
4. **Idempotency.**
   - Keyed on (strategy, day), plus the set of FEE row ids already applied.
   - `actual` is recomputed from the stored rows every time, never added to. A re-run,
     a restart, or a row seen twice changes nothing.
   - A late row for an already-reconciled day updates `actual` and keeps the status.
5. **Schema.** A new table only, created by `create_all`; there's no migration
   framework, and `_ensure_added_columns` is only needed for new columns on existing
   tables. It's a BACKEND-owned `db/models.py` hotspot.

## Consequences

- **The P&L shown in the views changes the morning after** (accepted): from the
  estimate to Alpaca's actual fees, with the flag showing which. The strategies' own
  stored numbers and intraday checks stay on the estimate.
- **Live sizing is unaffected.** XSP and QQQ size from the 09:30 fund snapshot of
  Alpaca's equity (ADR-0004), which already includes the real fees.
  `starting_equity + realized` (`IronFlyStrategy._equity`) is only the fallback when no
  fund source is injected (tests, replays), and it reads the session rows, which don't
  change.
- **The same-day daily-loss halt uses the estimate,** and isn't revisited after the
  true-up.
- **No double counting:** the view adds the difference (estimated − actual), never both
  amounts.
- **Backtests keep the published schedule.** Live and backtest results differ by the
  real fees.

## Ownership

- BACKEND: the activities reader, the `strategy_fee_actuals` table, the reconciler,
  the endpoint and the P&L views' true-up.
- The strategy owners: XSP changes its estimate default (0.61); QQQ LIVE adds its 0.04
  estimate and `fees_status` to its session rows.
- QA: tests for idempotency (the same row twice, a restart, a late row), attribution
  (shared account; per-execution rows versus the daily split; the unallocated
  remainder) and the view arithmetic (no double count).
