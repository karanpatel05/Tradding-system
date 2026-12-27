# Testing

How to run the test suites, what each one covers, and the regression catalog: every
past live incident and the test that pins it, so the same failure can't ship twice.

Owner: QA / test engineer. Every PR gets a test that fails without its fix. If an
incident has no such test, it goes in the catalog as **unpinned** until one is added.

## CI

`.github/workflows/ci.yml` runs on every pull request, on every push to `main`, and by
hand (`workflow_dispatch`). It has three jobs. Team rule: all must be green before a
PR merges. GitHub only enforces this once branch protection on `main` requires these
checks (only the repo owner can turn that on):

| Check name (exact) | What it runs | Typical time |
|---|---|---|
| `backend (pytest)` | Python 3.14, `pip install -r backend/requirements-dev.txt`, then the full `pytest` suite | ~4–5 min |
| `frontend (build + node tests)` | Node 26, `npm ci`, `vite build`, `node --test 'src/**/*.test.mjs'` | ~1 min |
| `landing page (tests + private-data check)` | Node 26, no packages: the tests in `Landing PAGE/`, then its build | seconds |

How the backend job is set up:
- **No secrets.** The workflow reads none. `APCA_*` and `TT_*` are blank, and
  `ENABLE_LIVE_ORDERS=false`. No `backend/.env` exists in CI, and a step fails the job if
  one appears.
- **Scratch DB.** `DATABASE_URL` points to a throwaway sqlite file in the runner
  workspace. `tests/__init__.py` refuses to start without a `DATABASE_URL`, or with one
  that names `trading.db` or `trading-live.db`.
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
(Alpaca keys, order routing) and the real databases (`backend/trading.db`, `trading-live.db`). The guards in
`backend/tests/__init__.py` and `backend/tests/_env_guard.py` refuse to run if any of
these hold:
- `DATABASE_URL` is unset or names `trading.db` or `trading-live.db`;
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
  every time in CI: two in `test_spy_broker_stops.py` (since deleted with the SPY fly,
  ADR-0013) and six in
  `test_xsp_broker_stops.py`. The busy-wait helpers (`_run_to`, `_until_unknown`) now
  park the runner where they stop (`SimClock.hold_at`). It stays parked until the test
  awaits the runner task, calls the next helper, or calls `clock.release()`. A new
  helper that waits for the runner and then lets the test change quotes or broker
  state must call `clock.hold_at(...)` the same way. A hold left in place for 30 s of
  real time fails the test rather than hanging. `tests/test_sim_clock.py` pins these
  rules.
- A replay of a real quote sequence belongs in a fixture file (`tests/fixtures/`) or in
  the test itself, with the date and time it was recorded.

## What each suite covers

The backend has ~140 test files and 987+ tests on `main` (2026-12-03):

| Area | Files | Covers |
|---|---|---|
| XSP iron fly | `test_iron_fly_*`, `test_xsp_*`, `test_expiry_evidence.py` | entry, stop guard, stop-close pricing, broker stop-limits, kill switch, expiry evidence and settlement, fund sizing, backtests, the strategy page API |
| Legacy SPY, read-only (ADR-0013) | `test_legacy_spy_ledger.py`, `test_legacy_spy_leftovers.py` | the removed SPY fly's frozen expiry history in the ledger (`app/broker/legacy_spy.py`); startup, allocation, kill switch and recovery ignoring its old rows; the journal keeping its past days |
| QQQ credit spread | `test_qqq_*` (+ `fixtures/qqq_spread_golden.json`) | signal and limit math against the runner's golden outputs, runner state machine (entry, 15:50 close, watcher retries, pin-risk alert), broker orders, expiry retirement, fund sizing, daily report |
| Broker / orders | `test_kill_switch.py`, `test_alpaca_*`, `test_broker_*`, `test_orders*`, `test_paper_routing_default.py` | Alpaca client, ownership tags, kill switch, paper-only routing, env guards |
| Engine / workers | `test_worker_*`, `test_recon*`, `test_resume*`, `test_strategies_architecture.py` | worker lifecycle, recovery, reconciliation, strategy directory and ledger |
| Market data | `test_market_*`, `test_tt_*`, `test_minute*`, `test_backfill_*`, `test_chart_*` | Tastytrade streamer, candles, history store, chart data |
| Backtest engine | `test_backtest*`, … | generic backtest runner and report plumbing |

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
| 2 | **`sell_short` expiry mismatch** (2026-12-02/03). Alpaca's FILL activity labels an opening short sale `sell_short`, but the order leg says `sell`. Expiry evidence didn't match, so settled legs stayed open. | #34 (`f25122c`) | `tests/test_expiry_evidence.py::test_opening_short_sale_activity_matches_its_sell_leg`; `tests/test_qqq_expiry.py` (the fixture uses `sell_short`, so `test_dec1_…`, `test_dec2_…` and others fail too) | Pinned, verified red |
| 3 | **Kill-switch naked short** (2026-11-24). The kill switch could sell an index long wing while its short was still open (unfilled, skipped, or capped by a lagging account read), leaving a naked short. | #14 (`ac4a2cb`, `50b52d6`) | `tests/test_iron_fly_kill_switch.py`: `test_short_skipped_before_closing_holds_every_long`, `test_short_with_account_mismatch_holds_every_long`, `test_short_capped_by_a_lagging_account_read_still_holds_the_longs`, `test_partial_then_cancelled_reports_the_remainder`, `test_spy_short_partial_fill_holds_spy_wing_but_allows_index_and_stock` | Pinned, verified red (wing hold removed; lagging-read check removed) |
| 4 | **Stray preview trading the real DB** (2026-12-02 → 12-03). A Claude-app preview of `.claude/launch.json` "backend" ran from the main checkout with the real `.env` and `trading.db`. It placed its own QQQ order on the paper account and overwrote the session row. | #42 (`1245b95`): single-trader `flock` lock; a second backend runs as a read-only observer; safe preview config | Lock: `tests/test_trader_lock.py`: `test_second_instance_is_observer`, `test_observer_refuses_every_order_path`, `test_observer_never_starts_a_worker`, `test_other_process_sees_observer_while_first_instance_trades`, `test_first_instance_takes_lock_and_releases_it_on_shutdown`. Preview config: `tests/test_preview_config.py` (builds the app's `Settings` from the preview's env over a live-looking `.env`: no Alpaca keys, routing off, never `trading.db`) | Pinned, verified red (`flock` removed; preview's Alpaca-key override dropped; preview pointed at `trading.db`). The preview's `.env` write path: row #9. |
| 5 | **A test wrote `ENABLE_LIVE_ORDERS` to the real `.env`** (2026-11-24). A test run through a symlinked `backend/.env` used the app's settings writer and switched order routing off for the live server. | #16 (`3adb592`) | `tests/test_paper_routing_default.py`: `test_env_writers_are_redirected_during_tests`, `test_guard_refuses_a_symlinked_env`, `test_guard_refuses_the_main_checkout_env`, `test_tests_never_see_real_credentials_or_routing`; plus the import-time guards in `tests/__init__.py` | Pinned, verified red (conftest redirect removed) |
| 6 | **Expired legs not retired** (2026-12-01/02). Expired in-app QQQ spread legs stayed `open` in the ledger after expiry, so the kill switch and reconciliation saw positions that no longer existed. | #32 (`7ab2cd0`) | `tests/test_qqq_expiry.py`: `test_dec1_worthless_put_spread_settles_and_leaves_the_ledger`, `test_dec2_both_itm_call_spread_nets_zero_shares`, `test_pin_case_keeps_delivered_shares_in_the_ledger_and_alerts_once`, `test_kill_switch_sees_nothing_to_close_after_confirmed_expiry`, `test_startup_recovery_books_confirmed_expiry_before_comparing` | Pinned, verified red (expiry eligibility disabled) |
| 7 | **QQQ close capped at width** (2026-12-02). The 15:50 final close of a deep-ITM call spread (QQQ261202C00663000/C00664000) went out at a $1.00 debit, the spread width. It didn't fill by 15:55, the watcher then hit a ConnectTimeout, and the spread was held to expiry. | Cap kept by design (ARCHITECT's recommendation). Backstops: #33 (`c5d1297`, quiet watcher retry and pin-risk alert) and #32/#34 (expiry settlement) | `tests/test_qqq_spread_runner.py::test_a_close_capped_at_the_width_that_cannot_fill_alerts_not_flat_once` (close never above $1.00, left working at 15:55, exactly one `NOT flat at 15:55` alert, never repeated). Cap: `tests/test_qqq_spread_logic.py::test_closing_limit_debit_matches_runner`. Backstops: `test_qqq_spread_runner.py::test_watcher_timeout_then_recovery_does_not_alert`, `::test_sustained_watcher_failure_alerts_once`, `::test_pin_between_strikes_alerts_once_per_checkpoint`, `tests/test_qqq_expiry.py::test_dec2_both_itm_call_spread_nets_zero_shares` | Pinned, verified red (alert removed; final close cancelled at the deadline) |
| 8 | **Alpaca's expiration liquidation** (2026-12-03, 15:45:06 ET). Alpaca itself closed the app's 51 QQQ 669/668P 0DTE spreads with a market order (`origin: "broker"`, `broker_reason: "options_expiration"`). The ledger counts only `tsys-` tagged orders, so the legs stayed in `app_net_positions()` (−51/+51): reconciliation failed on restart, the kill switch reported "Flatten incomplete", and drift warnings came every minute. The runner would have booked the legs unpriced or at its own last limit. | #52 (`f234576`): the ledger counts Alpaca's expiration closes, reduce-only and capped at the app's position. #51 (`8bc18fa`): the runner books them at Alpaca's per-leg fill prices. Deploy both in the same restart. | Ledger: `tests/test_ledger_broker_closes.py`: `test_dec3_liquidation_retires_the_app_spread`, `test_recovery_snapshot_is_clean_for_the_dec3_case`, `test_broker_close_larger_than_the_app_position_is_capped`, `test_partial_broker_close_leaves_the_rest`, `test_broker_close_is_applied_after_a_confirmed_expiry`. Runner: `tests/test_qqq_spread_runner.py`: `test_replay_of_2026_12_03_51_spreads_liquidated_at_014_006_booked_exactly`, `test_liquidation_before_the_close_is_booked_at_alpacas_fill_prices`, `test_liquidation_while_watching_is_booked_not_at_the_last_limit`, `test_a_liquidation_fill_without_a_price_is_alerted_and_never_closed_unpriced`, `test_a_whole_account_liquidation_is_capped_at_the_apps_own_position` | Pinned, verified red (ledger ignoring broker closes: 11 tests; runner never booking a liquidation: 8 tests). Short-only liquidation: row #11. |
| 9 | **A preview could rewrite the live service's `.env`** (found 2026-12-03, #4 follow-up). Any backend started from the main checkout loaded the real `backend/.env`. Its routing switch (`PUT /api/system/live-orders`) and Tastytrade credential save wrote that same file, so a preview could change the live `ENABLE_LIVE_ORDERS` at its next restart, or overwrite the OAuth pair. | ADR-0008 phases 1 and 2a: #61 (`7cf4e69`), one settings writer allowed only when `TS_LIVE_SERVICE=1` and the process is the trader; #62 (`7314c3f`), only the live launcher sets the flag, and preview and manual runs stay off the real `.env` and `trading.db` | `tests/test_settings_file.py`: `test_without_the_flag_both_routes_refuse_and_change_nothing`, `test_observer_may_never_write_even_with_the_flag`, `test_the_flag_in_the_settings_file_is_ignored`, `test_route_level_observer_gets_503_and_nothing_is_written`, `test_only_settings_file_can_write_the_settings_file`, `test_the_writer_scan_would_have_caught_the_old_writer`, `test_default_database_is_never_trading_db`. `tests/test_preview_config.py`: `test_the_preview_is_never_the_live_service`, `test_the_preview_loads_its_own_settings_file` | Pinned, verified red (`writes_allowed()` forced true: 5 tests). The launcher flag lives in a shell script with no unit test; on the live service it shows as `/health` `settings_writable: true`. |
| 10 | **Tastytrade session isolation** (ADR-0009, found 2026-12-03). Correction to an earlier gap: no code used a shared `.session_store.json`. Each process keeps its own SDK session in memory, and the SDK never replaces the refresh token. Dead `persist_session` / `session_store_path` settings implied otherwise. | #61 (`7cf4e69`) removed the dead settings; the pair's file write is #9 | `tests/test_settings_file.py::test_dead_session_store_settings_are_gone`, `tests/test_tt_session_isolation.py::test_building_the_session_is_process_local_and_writes_no_file` | Pinned, verified red (a session write to `.session_store.json` added). Whether Tastytrade limits concurrent use of one pair is a manual check: open gap 1. |
| 11 | **Short-only expiration liquidation** (#8 follow-up). Alpaca may close only the short and leave a far-OTM long to expire. The QQQ expiry evidence then turned Ambiguous on the broker fill, the expired long stayed in the ledger, and the same false alerts followed. | #56 (`073b4f9`): the expiry reconciler books Alpaca's short-only `options_expiration` fill and alerts any real ambiguity once | `tests/test_qqq_short_only_liquidation.py`: `test_short_only_liquidation_settles_short_at_alpacas_fill`, `test_partial_liquidation_booked_by_the_runner_then_the_rest_expires`, `test_both_legs_liquidated_and_never_booked`, `test_partial_close_of_one_leg_alerts_exactly_once_across_restarts`, `test_broker_close_without_a_price_is_ambiguous`, `test_short_liquidated_and_long_exercised_keeps_the_shares` | Pinned, verified red (#56's app changes reverted: 8 of 9 fail) |

### History: the SPY iron fly was removed (ADR-0013)

The SPY 0DTE iron fly was removed in two steps: #116 (`f9fc53a`, the iron-fly code) and
step 3 (`1560b54`, the backend). Its behaviour no longer exists, so its tests were
deleted rather than kept. **Removed behaviour:**
- SPY entries, sizing from the SPY fund snapshot, and the SPY strategy page;
- SPY broker stop-limits, the market close of a skipped SPY stop, and the SPY stub
  guard (XSP's broker stops, stub guard and capped-limit closes stay, pinned in
  `test_xsp_broker_stops.py`);
- physical delivery: holding SPY legs to expiry and selling delivered shares at once;
- the SPY backtest, research report, refresh job and archived page.

**Deleted tests:**
- step 3: `test_spy_archived`, `test_spy_backtest_refresh`, `test_spy_delivered_share_exit`,
  `test_spy_fly_backtest`, `test_spy_research_days`, `test_spy_research_report`;
- step 4: `test_spy_broker_stops`, `test_spy_fly_runner`, `test_spy_fund_sizing`.

**Kept and renamed** in this PR, because what they test still exists:

| Was | Now | Tests |
|---|---|---|
| `test_spy_expiry_ledger.py` | `test_legacy_spy_ledger.py` | the legacy SPY read path (below) |
| `test_spy_removed_leftovers.py` | `test_legacy_spy_leftovers.py` | old SPY rows are ignored |
| `test_spy_expiry_evidence.py` | `test_expiry_evidence.py` | the shared expiry-evidence reader QQQ uses (catalog #2) |
| `test_spy_fly_calendar.py` | `test_iron_fly_calendar.py` | the fly's trading calendar |
| `test_spy_fly_feed.py` | `test_iron_fly_feed.py` | the feed, incl. "a SPY close can't supply XSP's cash settlement" |
| `test_spy_fly_switch.py` | `test_iron_fly_switch.py` | XSP is live and SPY is removed |

**The legacy read path (`app/broker/legacy_spy.py`).** Alpaca's order history keeps
the SPY fly's tagged fills forever, and the ledger replays all of them. Expired SPY legs
and delivered shares leave no order, so their retirement exists only as the confirmed
expiry proofs in the kept SPY session rows. `legacy_spy.spy_expiry_adjustments()` reads
them; it never writes, and no new SPY expiry can occur. If it broke, past SPY legs
would reappear as live positions, and sold delivered shares as a phantom short that
recovery reports and the kill switch tries to buy back.
- **Pinned by `tests/test_legacy_spy_ledger.py`:**
  - `test_confirmed_expiration_retires_tagged_contract_in_normal_ledger`;
  - `test_legacy_reader_returns_retired_legs_and_delivered_shares`;
  - `test_sold_delivered_shares_leave_no_phantom_short`;
  - `test_covered_short_delivery_leaves_no_phantom_long`;
  - `test_without_the_delivered_shares_the_sale_would_be_a_phantom_short`.
- **Verified red:** with the reader returning nothing, all 5 fail.
- **Old rows:** `tests/test_legacy_spy_leftovers.py` pins that the old SPY rows never
  start a worker or raise errors at startup, never reach strategies or allocation, are
  ignored by the kill switch and recovery, and that the journal keeps the past SPY days.

**Catalog rows touched:**
- #2 now cites `test_expiry_evidence.py`; the fix is shared with QQQ, so it stays
  pinned.
- #3's SPY-wing kill-switch tests stay in `test_iron_fly_kill_switch.py`, because the
  kill switch still closes any app-owned option position.
- No other row was SPY-only.

### Open gaps

Known risks that no test pins yet, because the fix or the check hasn't been done.

1. **Concurrent use of one Tastytrade OAuth pair is unverified** (ADR-0009 item 5).
   A preview or observer on the live pair mints its own access tokens and could open its
   own DXLink stream. Whether Tastytrade limits that per grant is unknown. The manual
   check below was inconclusive on 2026-12-04, and the rerun is **on hold until the
   user decides**.
2. **Closed (ADR-0029, A2): the restart-window gap for the real databases.** A process
   without `TS_LIVE_SERVICE=1` stops before it opens `trading.db` or `trading-live.db`, and
   it could not send an order anyway (A1). Pinned in `tests/test_real_db.py` and
   `tests/test_order_arming.py`.

### Manual check: concurrent Tastytrade sessions (ADR-0009 item 5)

**Status:** first run on Fri 2026-12-04 was inconclusive (results below). A rerun of
the stream phase was prepared for Mon 2026-12-07, 17:15–17:20 ET, and is **on hold until
the user decides** (team pause, 2026-12-04).

**Who runs it:** the script reads the live OAuth pair, which auto mode only allows
through the user's exact-command permission rule. Any other command reading
`backend/.env` stays blocked, and QA never works around that. `com.karan.spreadlive` is
stopped. If it's running again, the script refuses: stop and ask the PM. Never start or
restart it.

**Command:** this exact string is the user's permission rule. The script must stay at
this path:

```bash
/Users/karanpatel/Tradding-system/.venv/bin/python /Users/karanpatel/Tradding-system/.claude/worktrees/ci-setup-10f8e5/scripts/qa/tt_concurrent_session_check.py --env /Users/karanpatel/Tradding-system/backend/.env --report /Users/karanpatel/tt_check.json
```

**Script:** `scripts/qa/tt_concurrent_session_check.py`, standalone, using only the
`tastytrade` SDK. It doesn't import the app, has no Alpaca keys or DB, places no
orders, and never prints the pair; any SDK error is scrubbed of it. It refuses to start
if any of these hold:
- `/health` trader isn't true;
- an app position is open, or the positions can't be read (an Alpaca note);
- spreadlive is running;
- it's outside 17:15:00–17:20:00 ET on a weekday.

**Schedule:** about 40 min. Not before 17:15: XSP reads its 16:00 settlement value
through the live stream until about 17:01, and the backtests publish at 17:00. QQQ/SPY
bid/ask keep updating after hours, overnight included, so the run stays measurable.

| Phase | Starts | Length | What runs |
|---|---|---|---|
| Baseline | +0 min | 10 min | the live service alone |
| Token | +10 min | 5 min | the second session mints an access token |
| Stream | +15 min | 15 min | the second session also opens its own DXLink stream on QQQ/SPY |
| Recovery | +30 min | 10 min | second session closed |

**What it watches on the live service (read-only):**
- QQQ/SPY bid/ask/last changes from `GET /api/market/quotes`, every 2 s (changes per
  minute, longest gap). The XSP price is reported only, since it doesn't tick after hours.
- `GET /api/auth/status`, every 15 s.
- New Tastytrade/DXLink error lines in `~/Library/Logs/trading-system.err.log`:
  401/403/429, unauthorized, invalid_grant, session limit, DXLink drop or connect
  failure.
  - **A DXLink drop whose close reason is 1012 "Service Restart"** is recorded and
    counted, but doesn't abort. That's Tastytrade restarting its streaming server: all
    eight drops in the log before Friday's run were 1012, with no second session.
  - A drop with any other close reason, or with no reason found within 15 s, still
    aborts. The close reason is taken only from the drop's own traceback (the lines
    before the next log record), so another websocket's close line can't relabel it.
    `tests/test_qa_tt_check_scan.py` pins this in CI.

**Abort:** the second session closes at once if any of these happen:
- live quotes freeze for more than max(60 s, 3× the baseline's longest gap);
- live auth is down twice in a row;
- a counted error line appears.

**Verdict:**
- **PASS:** no abort, and during the token and stream phases quote changes per minute
  stay at least half the baseline, the longest gap stays at most max(30 s, 2× the
  baseline's), and there are no new auth-down samples or counted error lines.
- **INCONCLUSIVE:** fewer than 5 changes a minute in the baseline.
- **FAIL:** anything else. A FAIL triggers ADR-0009's follow-up: observers skip the
  shared streamer.

**Results:**
- **2026-12-04, 09:30:11–09:42:00 ET (at the open): INCONCLUSIVE.** The script's verdict
  was FAIL, on the log-line rule. The second session minted a token at 09:33:00 with
  no error. At 09:34:30 the live streamer logged a DXLink drop, close reason 1012
  "Service Restart", and the script aborted before the stream phase. Live quotes never
  froze:

  | Phase | Quote changes/min | Longest gap | Auth down |
  |---|---|---|---|
  | Baseline | 11.4 | 8.2 s | 0 of 12 |
  | Token | 12.0 | 5.7 s | 0 of 6 |
  | Recovery | 11.9 | 5.1 s | 0 of 30 |

  XSP was fresh at 09:42. No evidence the second session disturbed the live service,
  but the stream phase was never tested.
- **Rerun:** on hold until the user decides.

### Adding a row

When a live incident is fixed:
1. Add a row with the date, the PR, and the test node IDs.
2. Break the fix on purpose and confirm the test fails. Then restore the fix.
3. If the fix can't be tested, list it as unpinned and say why.
