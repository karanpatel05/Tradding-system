# ADR-0012: Book Alpaca's real fees, reconciled the next day

Status: **Accepted.** The user decided on 2026-12-08 ("Book real fees"), relayed by the PM.
Built and live:
- QQQ's estimate, #98;
- the true-up table and the reconciler, #99;
- the backtest rates, #100;
- the reconciler fixes (it skips market hours, drops vanished shares and never books a
  credit), #104.

This ADR is the ARCHITECT's design check.
Date: 2026-12-08 · Base: `origin/main` 0e76657

## Context

The app estimates fees today; it never books what Alpaca actually charged.

- **XSP:** the runner books `fees_per_contract × qty` on every fill (`IronFlyParams`,
  default $1.00), and the session's `realized_pnl` is net of that.
- **QQQ:** the runner books no fees at all (`qqq_credit_spread/expiry.py`: "the runner
  books no fees").
- **Backtests:** they use Alpaca's published schedule (`services/alpaca_option_costs.py`).
  This ADR moves them to the measured rates; see Consequences.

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
   - Each session carries `fees_status: "estimated"`. The intraday risk checks keep
     using the estimate: XSP's daily-loss check computes `mtm + extra_pnl − fees` from
     the session's `fees` field.
   - **Source of the estimates:** BACKEND's measurement of the actual paper FEE
     activities (`alpaca-fees-2026-12-08.md` in the team's shared notes). They are about
     $0.61 per contract per fill for XSP and $0.04 for QQQ. The build's tests pin these
     values.
   - **QQQ's expiry booking moves with its runner.** `qqq_credit_spread/expiry.py`
     keeps `FEES = 0.0` to match the runner, so it must use the same 0.04 estimate, or
     the runner's sessions and the expiry-booked sessions disagree. The XSP settlement
     and expiry paths must likewise use the session's estimate.
2. **Next day: a separate true-up record, not a rewrite of the session.**
   - A new table, `strategy_fee_actuals`, keyed on (strategy_key, day): estimated,
     actual, the FEE row ids, status and booked_at. A backend reconciler fills it from
     Alpaca's FEE rows once they post. It runs read-only (GET
     `/v2/account/activities`) at startup and on a schedule, like the expiry monitors.
   - **The strategy session rows aren't rewritten,** and the reconciler only looks at
     terminal days, never today's open or closing session. So it can't change an
     intraday daily-loss evaluation or race a runner's loop.
   - Leaving the session rows alone keeps XSP's leg-fee-sum invariant (runner.py,
     around line 2116), so that check needs no change. It also avoids races with the
     runners' stale-copy saves.
   - The P&L views (directory today, month and year; the calendar; the journal) show
     `realized_pnl + (estimated − actual)` with `fees_status: "estimated" | "actual"`, beside `fees` (the amount inside that net) and `gross` = net + fees (#231; until #231 the flag itself was named `fees`).
   - A read-only endpoint, `GET /api/account/activities?date=&types=`, is observer-safe
     and shows no account ids.
3. **Attribution to strategies.** Per TRADING MONITOR's row shapes, FEE rows carry **no
   order id, symbol or quantity**. Per-execution types have only an execution_id, whose
   join to FILL ids is unverified. ORF, TAF, REG and CAT are account-wide daily totals.
   No id join is needed: every fee type is either index-only or a uniform rate per unit,
   so each trade date's actual total of each type splits exactly across that day's
   FILLs:
   - ICF and EPI: XSP only;
   - OCC and ORF: by contracts;
   - TAF: by contracts sold;
   - REG: by sale proceeds;
   - CAT: by FILL rows (trades).

   **Shared account:** the split runs over **all** of the day's FILLs. A FILL is
   attributed to a strategy only when it belongs to the app: its order carries the
   strategy's `tsys-` client id, or it's an Alpaca liquidation of an app position (#52).
   The share of any other FILL, such as another tool on the same account, stays
   **unattributed**, and is shown and logged once. Symbol root alone isn't enough,
   because another tool could trade QQQ or XSP on this account.
   **Privacy:** the aggregate rows' descriptions contain the account number. It is
   redacted everywhere: stored rows, logs and the endpoint.
4. **Idempotency and timing.**
   - FEE rows post under the trade date, from about 15 minutes after the fill up to
     after midnight UTC (CAT). The reconciler reads a window [D, D + 2] and keys on each
     row's own `date`. It books day D once all seven fee types for D are present, or
     after a cutoff, with the status showing which.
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
- **Backtests use the measured real rates** (the user, 2026-12-08: "BAcktest data will
  show real commion"; they chose "Use measured real rates"). This replaces "backtests
  keep the published schedule".
  - **The XSP backtest stays at $0.55 per contract per fill.** That is the measured
    1-fly rate: Cboe's $0.07 EPI isn't charged under 10 contracts, and the backtest
    models one fly. XSP's **live** same-day estimate stays $0.61, for 10+ lot orders.
    (Refined by the user on 2026-12-08, relayed by the PM.)
  - The QQQ backtest adds the observed OPT TAF, **about $0.0028 per contract sold**,
    **for QQQ only**. The archived SPY backtest is unchanged, so the TAF is a parameter
    that is off for SPY in the shared `alpaca_option_costs.option_costs`. That module's
    `COST_MODEL` text ("FINRA trading activity fees are $0") is updated for QQQ.
  - Commission stays $0.
  - The rates cite `alpaca-fees-2026-12-08.md`.
  - Stored backtest results change only at the next backtest refresh.
  - Live and backtest costs then differ only by day-to-day variation in the real
    fees.

## Ownership

- BACKEND: the activities reader, the `strategy_fee_actuals` table, the reconciler,
  the endpoint and the P&L views' true-up.
- The strategy owners:
  - XSP changes its estimate default (0.61) and checks its settlement path uses it;
  - QQQ LIVE adds its 0.04 estimate and `fees_status` to its session rows, **and to
    the expiry booking** (`qqq_credit_spread/expiry.py`, `FEES`).
- QA: tests for idempotency (the same row twice, a restart, a late row), attribution
  (shared account; per-execution rows versus the daily split; the unallocated
  remainder) and the view arithmetic (no double count).
