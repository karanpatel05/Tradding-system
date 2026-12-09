# ADR-0013: Remove the archived SPY iron fly from the app

Status: **Accepted.** Every step is done:
- step 0, the safety check, passed;
- step 1, the schedule (#105);
- step 2, the UI (#106);
- step 3, the backend (#108);
- step 4, `iron_fly/` (#116);
- step 5, tests and catalog (#119);
- step 6, the docs (#117).

It's live on 9e24a7d (restart 2026-12-09, 13:33 ET).
- **Past SPY days stay visible in the journal and calendar** (the user: "Keep them
  visible"). The ledger retires past SPY legs and shares through `broker/legacy_spy.py`.

The user decided on 2026-12-08 ("REMOVE SPY FOR NOW
COMPLETLY"; scope "From the whole app"), relayed by the PM. Past SPY data stays in the
database for the record.
Date: 2026-12-08 · Base: `origin/main` 6f95b5f · Supersedes: ADR-0003's "SPY stays
registered for its history"

## Scope

Remove the **SPY iron fly strategy** (`spy_iron_fly`) everywhere: the Strategies page
entry, its code, its backtests and report, and its daily backtest refresh.

**Out of scope:** SPY as a **market symbol** stays. That covers the chart, the market
overview, the minute archive's default symbols (`market_archive_symbols`) and the legacy
EMA regime symbol. They are data, not the strategy.

## Inventory (on 6f95b5f)

| Area | What goes | Owner |
| --- | --- | --- |
| Strategy | `SpyIronFlyStrategy` (and its export in `iron_fly/__init__.py`); `IronFlyParams.for_spy`; the physical-delivery and broker-expiry branches in `iron_fly/runner.py` (about 28 references); `iron_fly/spy_settlement.py`; the SPY parts of `iron_fly/store.py` (see "Ledger" below for what stays) | XSP |
| Registry and API | `registry.py` entry and import; `routers/iron_fly.py` `fly_routes("spy_iron_fly")`; `services/alerts.py` `spy_fly_error`; `fund_allocation` `UNIT_CAPITAL` and `UNIT_LABEL` `spy_iron_fly`; `config.py` `XSP_FLY_STOP_CLOSE_MARKET` (SPY only) and the SPY comments; `engine/worker.py` SPY share handling in `close_open_trades` | BACKEND |
| Startup tasks | `main.py` `monitor_stopped_spy_expiries`; `engine/recovery.py` `reconcile_pending_spy_expiries` and the SPY settlement versions; `engine/reconciliation.py` `spy_expiry_pending` and `reconcile_spy_share_close` | BACKEND, after the safety check |
| Kill switch | `broker/orders.py` `spy_share_lock`, `_spy_option_legs`, `submit_delivered_spy_exit`. The generic flatten stays | BACKEND, after the safety check |
| Backtests | `backtest/spy_iron_fly.py`; `services/spy_research_report.py`; the SPY entries in `services/backtest_reports.py`; `backend/scripts/refresh_spy_backtest.py`, `run_spy_fly_backtest.py`, `spy_research_days.py`, `backfill_spy_leg_detail.py`; the bundled `backend/app/data/backtests/spy_iron_fly/`; SPY's use of `alpaca_option_costs` (the function stays for QQQ) | BACKEND (services and scripts), XSP (the iron-fly backtest pieces) |
| Schedule | Docker refresher `REFRESH_JOBS` drops `spy` (in progress); the Mac LaunchAgent `com.tradingsystem.spy-backtest-refresh` is unloaded. `scripts/install_spy_backtest_refresh.py` (repo root) **also installs QQQ's job** (`--strategy qqq`), so it's renamed (e.g. `install_backtest_refresh.py`), not deleted. The `spy` choice is dropped, and the default becomes `qqq` (or the argument is required), since today it defaults to `spy` | SYSTEM MAINTAINENCE |
| Frontend | the SPY strategy page, cards and backtest views in `StrategiesTab`, `StrategyDetail`, `strategyData`, `strategyUi`, and `backtests/*` (`BacktestPnlTree`, `backtestTradeDetail.js` and others). Chart and market references to the SPY symbol stay | FRONTEND |
| Tests | the 14 SPY-only files (`test_spy_*.py`) are deleted; shared tests that use `for_spy` or `spy_iron_fly` are updated | QA, with each owner |
| Docs | README's SPY section; `docs/architecture/overview.md` and `ownership.md`; status notes on ADR-0003 and ADR-0006 | ARCHITECT |

## Safety

1. **Read-only check first** (TRADING MONITOR, before any code that removes SPY handling
   merges). It confirms each of these:
   - no SPY options or SPY shares in the app ledger (`app_net_positions`) or the
     account;
   - no working app (`tsys-`) SPY orders;
   - `spy_expiry_pending()` is false;
   - no open SPY share delivery (`open_spy_deliveries()` is empty).

   If any of these fails, stop and report; the SPY handling stays until it's resolved.
   **Result: passed** on live 5184e21, 2026-12-08 22:32 ET (TRADING MONITOR):
   - no positions on the account, and all 12 SPY trades closed;
   - the 3 SPY sessions settled, with nothing pending;
   - no deliveries; the strategy stopped; the SPY refresh LaunchAgent already unloaded.

   The working-orders check is indirect (the last SPY intent was 12-02, and every order
   was a DAY order on an expired 0DTE leg). Startup recovery compares open orders anyway.
2. **The ledger keeps its historical SPY retirement, permanently.** `app_net_positions`
   replays the full Alpaca order history. Expired SPY legs leave it only through the
   confirmed expiry adjustments stored in the SPY session rows
   (`iron_fly.store.spy_expiry_adjustments`). If that code is removed, every past
   expired SPY leg reappears as a live position. Recovery would then report false
   mismatches, and the kill switch would try to close positions that don't exist.
   - So the adjustment reader moves to a small legacy module (for example
     `broker/legacy_spy.py`, BACKEND) that reads the kept rows, read-only.
   - It must return **both** of its outputs, the retired option quantities **and the
     delivered `shares`**. `_apply_expiry` adds the shares to `net["SPY"]`; without
     them, the tagged sells of delivered shares would show as a phantom **short SPY
     stock** position that the kill switch would try to buy back.
   - The `days["SPY"]` call site in `app_net_positions` stays.
   - Once the check above passes, these adjustments are frozen: no new SPY expiries
     can occur.
   - **This is distinct from the SPY share-close reconciliation,** which goes:
     `reconcile_spy_share_close`, `SpyShareClose`, `_delivery_exits` and the
     fractional-SPY check in `broker/ledger.py` (BACKEND, after the safety check), and
     their callers in `orders.py`, `engine/reconciliation.py` and `spy_settlement.py`.
3. **The kill switch stays generic.** `flatten_all` still closes any app net position,
   including any legacy SPY symbol. Only the SPY-specific delivered-share lock and
   wing-hold go, after the safety check.
4. **XSP must be unaffected.** The iron-fly code is shared, so the XSP session does the
   `iron_fly/` removal itself. That means `runner.py`, `params.py` and `store.py`,
   keeping every XSP path and test green.
   - It waits until XSP's final-rule PR has merged, so there are never two writers on
     `runner.py`.
   - `expiry_evidence.py` **stays**: QQQ's expiry imports it. Only its SPY naming is
     tidied.
5. **Database: keep everything, change nothing.** The SPY session rows in the shared
   `xsp_fly_sessions` table, its `trades`, `strategy_state` and the `spy_fly_halt` flag
   all stay for the record, with no migration and no deletion. The `fund_allocations`
   rows that mention SPY are already ignored. The legacy `option_positions` table (25
   closed `strategy_2` SPY rows from the retired calendar strategy) stays unchanged too.
   The ledger doesn't read it; only the journal and the one-time stale-row closer in
   `db/base.py` do, and both are untouched.
6. **Historical display.** The Strategies page and the Allocation tab drop SPY.
   *Default:* the journal and calendar keep showing past SPY days, since they sum the
   kept trade rows (the record). If the user wants SPY hidden there too, that's a
   separate small change.

## Merge order

0. **TRADING MONITOR:** the read-only safety check, reported to the PM.
1. **SYSTEM MAINTAINENCE:** drop `spy` from the Docker refresher (in progress); rename
   the installer; unload the Mac SPY refresh LaunchAgent, with the user's OK. None of
   this touches the trading service.
2. **FRONTEND:** remove the SPY strategy UI. That's safe before the backend changes,
   since the backend still serves SPY until step 3.
3. **BACKEND:** the registry, routes, allocation, alerts, config, backtest services and
   scripts, and the bundled SPY data; the startup tasks, the reconciliation and the
   kill-switch SPY parts (after step 0); the legacy ledger module.
4. **XSP:** the `iron_fly/` removal (`SpyIronFlyStrategy`, `for_spy`,
   `spy_settlement.py`, the physical-delivery branches). This goes after step 3, which
   removes the registry import, and after XSP's final-rule PR.
5. **QA:** delete the SPY-only tests, update the shared ones, and mark the regression
   catalog's SPY rows as history.
6. **ARCHITECT:** the docs.

**Deploy:** one restart after steps 3 and 4, by SYSTEM MAINTAINENCE, outside 09:30–17:05
ET. Afterwards check:
- `/health` (`trader`, `settings_writable`);
- startup recovery is **clean**, with no phantom SPY legs (that proves the legacy
  ledger module works);
- the kill switch reports flat.

The `backend/data_cache/spy_*` files on the Mac aren't in Git and stay on disk.
SYSTEM MAINTAINENCE may archive them.

## Consequences

- SPY can't be restarted without bringing the code back from Git history; "for now" is
  a code revert, not a switch.
- The legacy ledger module is a permanent, small piece of SPY code, needed for as long
  as Alpaca's order history contains SPY fills.
- ADR-0003 and ADR-0006's SPY parts become history.
