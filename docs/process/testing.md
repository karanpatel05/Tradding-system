# Testing

How to run the test suites, what each one covers, and the regression catalog: every
past live incident and the test that pins it, so the same failure can't ship twice.

Owner: QA / test engineer. Every PR gets a test that fails without its fix. If an
incident has no such test, it goes in the catalog as **unpinned** until one is added.

## CI

`.github/workflows/ci.yml` runs on every pull request, on every push to `main`, and by
hand (`workflow_dispatch`). It has two jobs. Team rule: both must be green before a
PR merges. GitHub only enforces this once branch protection on `main` requires these
checks (only the repo owner can turn that on):

| Check name (exact) | What it runs | Typical time |
|---|---|---|
| `backend (pytest)` | Python 3.14, `pip install -r backend/requirements-dev.txt`, then the full `pytest` suite | ~4–5 min |
| `frontend (build + node tests)` | Node 26, `npm ci`, `vite build`, `node --test 'src/**/*.test.mjs'` | ~1 min |

How the backend job is set up:
- **No secrets.** The workflow reads none. `APCA_*` and `TT_*` are blank, and
  `ENABLE_LIVE_ORDERS=false`. No `backend/.env` exists in CI, and a step fails the job if
  one appears.
- **Scratch DB.** `DATABASE_URL` points to a throwaway sqlite file in the runner
  workspace. `tests/__init__.py` refuses to start without a `DATABASE_URL`, or with one
  that names `trading.db`.
- **UTC clock.** The runner's clock is UTC, with no `TZ` override. The suite passes on UTC
  and on the production Mac's Central time.
- **Caches.** pip and npm are cached, keyed on the requirements files and
  `package-lock.json`.

Other workflow behaviour:
- A newer push to a PR cancels that PR's older run. Runs on `main` are never cancelled.
- If you rename a job, update the branch-protection required checks too. Otherwise
  GitHub waits forever for a check name that no longer exists.

## Running the tests locally

Run tests from a **git worktree**, never from the main checkout
(the repository folder the live service runs from). That checkout holds the real `backend/.env`
(Alpaca keys, order routing) and the real `backend/trading.db`. The guards in
`backend/tests/__init__.py` and `backend/tests/_env_guard.py` refuse to run if any of
these hold:
- `DATABASE_URL` is unset or names `trading.db`;
- `backend/.env` is a **symlink** (2026-11-24: a test run through a symlinked `.env`
  switched order routing off for the live server);
- `backend/.env` sits in the main checkout (where `.git` is a directory).

A worktree with **no** `backend/.env` is the simplest setup. The tests blank every
credential anyway. If you need a `.env` in a worktree, for example to run the app,
**copy** it (`cp`). Never symlink it.

### Backend

From the worktree root:

```bash
cd backend && DATABASE_URL="sqlite+aiosqlite:///$PWD/_t_local.db" "$(git rev-parse --path-format=absolute --git-common-dir)/../.venv/bin/python" -m pytest -q
```

The command above borrows the main checkout's venv, which already has pytest. To make
your own venv instead, run this once:

```bash
python3.14 -m venv .venv && .venv/bin/pip install -r backend/requirements-dev.txt
```

The local run takes ~3 minutes, and about 80 seconds of that is three wall-clock
stop-close tests (`--durations=10` lists them). Useful variants:
- one file: `python -m pytest -q tests/test_qqq_expiry.py`
- one test: `python -m pytest -q "tests/test_iron_fly_stop_guard.py::test_the_midday_stub_does_not_fire"`
- match CI's clock: prefix the command with `TZ=UTC`

`*.db` is git-ignored, so the scratch DB is never committed. Delete it whenever you like.

### Frontend

```bash
cd frontend && npm ci && npm run build && node --test 'src/**/*.test.mjs'
```

### Rules for tests

- No test may reach a real broker or data feed. Fakes live in `tests/fly_fakes.py`,
  `tests/test_iron_fly_sim.py` (`FakeFeed`, `SimClock`) and the per-file `broker`
  fixtures.
- Settings writers (`system._ENV_PATH`, `auth_routes._ENV_PATH`) go to a temp file in
  every test. The autouse fixture in `conftest.py` sets this up.
- A runner on `SimClock` advances sim time as fast as the event loop allows, including
  while the test awaits real I/O (a DB read). On a slow CI runner it then gets past a
  window the test is still setting up. Tests passed every time on the Mac but failed
  every time in CI: two in `test_spy_broker_stops.py` and six in
  `test_xsp_broker_stops.py`. The busy-wait helpers (`_run_to`, `_until_unknown`) now
  park the runner where they stop (`SimClock.hold_at`). It stays parked until the test
  awaits the runner task, calls the next helper, or calls `clock.release()`. A new
  helper that waits for the runner and then lets the test change quotes or broker
  state must call `clock.hold_at(...)` the same way. A hold left in place for 30 s of
  real time fails the test rather than hanging.
- A replay of a real quote sequence belongs in a fixture file (`tests/fixtures/`) or in
  the test itself, with the date and time it was recorded.

## What each suite covers

The backend has ~140 test files and 987+ tests on `main` (2026-12-03):

| Area | Files | Covers |
|---|---|---|
| XSP / SPY iron fly | `test_iron_fly_*`, `test_xsp_fly_*`, `test_spy_*` | entry, stop guard, stop-close pricing, broker stop-limits, kill switch, expiry evidence and settlement, fund sizing, backtests, the strategy page API |
| QQQ credit spread | `test_qqq_*` (+ `fixtures/qqq_spread_golden.json`) | signal and limit math against the runner's golden outputs, runner state machine (entry, 15:50 close, watcher retries, pin-risk alert), broker orders, expiry retirement, fund sizing, daily report |
| Broker / orders | `test_kill_switch.py`, `test_alpaca_*`, `test_broker_*`, `test_orders*`, `test_paper_routing_default.py` | Alpaca client, ownership tags, kill switch, paper-only routing, env guards |
| Engine / workers | `test_worker_*`, `test_recon*`, `test_resume*`, `test_strategies_architecture.py` | worker lifecycle, recovery, reconciliation, strategy directory and ledger |
| Market data | `test_market_*`, `test_tt_*`, `test_minute*`, `test_backfill_*`, `test_chart_*` | Tastytrade streamer, candles, history store, chart data |
| Other strategies / research | `test_ema_*`, `test_crossover_*`, `test_optimizer*`, `test_backtest*`, … | legacy and research strategies |

The frontend has 41 `node:test` tests next to their modules in `frontend/src/**`. They
cover chart math, market data, alerts, workspace layout, market-tick sockets, backtest
P&L tables and builder payoff stats. The vite build catches broken imports. There are no
component or browser tests.

## Regression catalog

"Pinned" means the listed test **fails** when the fix is broken. On 2026-12-03 each row
marked *verified red* was checked by mutating the fix in a scratch copy of `main` and
watching the test fail.

| # | Incident (date) | Fix | Pinning tests | Status |
|---|---|---|---|---|
| 1 | **Stub-quote false stops** (2026-11-25). Stub offers on XSP shorts (bid 4.52 / ask 9.99 vs stop 7.875 at 09:46; bid 4.54 / ask 10.00 vs stop 5.70 at 12:08) would have stopped out shorts that weren't past their stop. | #17 (`3036acb`, `7ae30a9`); the stop-close cap moved to the nickel in `7923e2e` | `tests/test_iron_fly_stop_guard.py`: `test_todays_recorded_quote_does_not_fire`, `test_the_midday_stub_does_not_fire`, `test_a_real_gap_with_a_wide_spread_still_fires_on_the_bid`, `test_stale_and_one_sided_quotes_never_fire`, `test_a_wide_stub_quote_after_entry_does_not_stop_the_short`, `test_a_stub_whose_mid_is_past_the_stop_does_not_fire`, `test_a_stale_quote_past_the_stop_does_not_fire`, `test_todays_three_replays_unchanged`; XSP pricing: `tests/test_xsp_fly_sim.py::test_xsp_stop_close_is_priced_on_the_nickel_within_the_cap` | Pinned, verified red (bid→ask on a wide quote; stale check removed) |
| 2 | **`sell_short` expiry mismatch** (2026-12-02/03). Alpaca's FILL activity labels an opening short sale `sell_short`, but the order leg says `sell`. Expiry evidence didn't match, so settled legs stayed open. | #34 (`f25122c`) | `tests/test_spy_expiry_evidence.py::test_opening_short_sale_activity_matches_its_sell_leg`; `tests/test_qqq_expiry.py` (the fixture uses `sell_short`, so `test_dec1_…`, `test_dec2_…` and others fail too) | Pinned, verified red |
| 3 | **Kill-switch naked short** (2026-11-24). The kill switch could sell an index long wing while its short was still open (unfilled, skipped, or capped by a lagging account read), leaving a naked short. | #14 (`ac4a2cb`, `50b52d6`) | `tests/test_iron_fly_kill_switch.py`: `test_short_skipped_before_closing_holds_every_long`, `test_short_with_account_mismatch_holds_every_long`, `test_short_capped_by_a_lagging_account_read_still_holds_the_longs`, `test_partial_then_cancelled_reports_the_remainder`, `test_spy_short_partial_fill_holds_spy_wing_but_allows_index_and_stock` | Pinned, verified red (wing hold removed; lagging-read check removed) |
| 4 | **Stray preview trading the real DB** (2026-12-02 → 12-03). A Claude-app preview of `.claude/launch.json` "backend" ran from the main checkout with the real `.env` and `trading.db`. It placed its own QQQ order on the paper account and overwrote the session row. | #42 (`1245b95`): single-trader `flock` lock; a second backend runs as a read-only observer; safe preview config | `tests/test_trader_lock.py`: `test_second_instance_is_observer`, `test_observer_refuses_every_order_path`, `test_observer_never_starts_a_worker`, `test_other_process_sees_observer_while_first_instance_trades`, `test_first_instance_takes_lock_and_releases_it_on_shutdown` | Lock pinned, verified red (`flock` removed). **The `launch.json` half (scratch DB, `ENABLE_LIVE_ORDERS=false`, blank keys) has no test.** |
| 5 | **A test wrote `ENABLE_LIVE_ORDERS` to the real `.env`** (2026-11-24). A test run through a symlinked `backend/.env` used the app's settings writer and switched order routing off for the live server. | #16 (`3adb592`) | `tests/test_paper_routing_default.py`: `test_env_writers_are_redirected_during_tests`, `test_guard_refuses_a_symlinked_env`, `test_guard_refuses_the_main_checkout_env`, `test_tests_never_see_real_credentials_or_routing`; plus the import-time guards in `tests/__init__.py` | Pinned, verified red (conftest redirect removed) |
| 6 | **Expired legs not retired** (2026-12-01/02). Expired in-app QQQ spread legs stayed `open` in the ledger after expiry, so the kill switch and reconciliation saw positions that no longer existed. | #32 (`7ab2cd0`) | `tests/test_qqq_expiry.py`: `test_dec1_worthless_put_spread_settles_and_leaves_the_ledger`, `test_dec2_both_itm_call_spread_nets_zero_shares`, `test_pin_case_keeps_delivered_shares_in_the_ledger_and_alerts_once`, `test_kill_switch_sees_nothing_to_close_after_confirmed_expiry`, `test_startup_recovery_books_confirmed_expiry_before_comparing` | Pinned, verified red (expiry eligibility disabled) |
| 7 | **QQQ close capped at width** (2026-12-02). The 15:50 final close of a deep-ITM call spread (QQQ261202C00663000/C00664000) went out at a $1.00 debit, the spread width. It didn't fill by 15:55, the watcher then hit a ConnectTimeout, and the spread was held to expiry. | Cap kept by design (ARCHITECT's recommendation). Backstops: #33 (`c5d1297`, quiet watcher retry and pin-risk alert) and #32/#34 (expiry settlement) | Cap behaviour: `tests/test_qqq_spread_logic.py::test_closing_limit_debit_matches_runner` (two golden rows sit at the width). Backstops: `tests/test_qqq_spread_runner.py::test_watcher_timeout_then_recovery_does_not_alert`, `::test_sustained_watcher_failure_alerts_once`, `::test_pin_between_strikes_alerts_once_per_checkpoint`, `tests/test_qqq_expiry.py::test_dec2_both_itm_call_spread_nets_zero_shares` | **Partly unpinned.** The `"QQQ spread NOT flat at 15:55"` alert in `QqqSpreadRunner.do_final_close`, which tells a human a capped close didn't fill, has **no test** (`grep -rn "NOT flat" backend/tests` finds nothing). |

### Open gaps (to be filled by QA)

1. **#7:** a runner test showing that a final close left unfilled at the $1.00 cap ends
   in `closing` status with exactly one `NOT flat` alert, and that the order is left
   working (`cancel_at_deadline=False`).
2. **#4:** a test that reads `.claude/launch.json` and checks that its backend config
   sets a `DATABASE_URL` that isn't `trading.db`, `ENABLE_LIVE_ORDERS=false` and blank
   Alpaca keys.

### Adding a row

When a live incident is fixed:
1. Add a row with the date, the PR, and the test node IDs.
2. Break the fix on purpose and confirm the test fails. Then restore the fix.
3. If the fix can't be tested, list it as unpinned and say why.
