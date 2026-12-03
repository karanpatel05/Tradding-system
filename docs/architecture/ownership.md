# Module ownership

Owner: ARCHITECT. Status: current as of `origin/main` 90acfae (2026-12-03).

**Purpose:** two sessions never edit the same area at the same time. Each path below has
**one owning session**:

- The owner writes changes to it, or approves someone else's change to it.
- Anyone else who needs a change there asks the owner through the PM, or gets a
  PM-scheduled slot (see "Shared hotspots").

Tests follow their module: `backend/tests/test_<area>*.py` belongs to the owner of `<area>`.

Rows marked **(proposed)** are the ARCHITECT's reading of git history. They are not
yet confirmed by the PM or the user; see "Open questions".

## Sessions

| Session | Role |
| --- | --- |
| PM | Coordinates, routes user decisions; does no hands-on work. |
| ARCHITECT | System design, design reviews, this file, `docs/architecture/`, `docs/decisions/`. |
| VERSION CONTROL | Reviews and merges PRs with the user's approval; branches. Owns no code. |
| BACKEND | Broker, ledger, engine, recovery, routers, fund allocation, auth/host guard, market data. |
| FRONTEND | `frontend/src` except the chart workspace. |
| CHART | Chart workspace (front end and its data endpoints). |
| SYSTEM MAINTAINENCE | `scripts/`, LaunchAgent, deploy; the only session that restarts the live server. |
| XSP strategy | `backend/app/strategies/iron_fly/` (XSP live, SPY archived). |
| QQQ LIVE STRATEGY | `backend/app/strategies/qqq_credit_spread/`. |
| Strategy section | Strategies-screen contracts (proposed scope, below). |
| CODE REVIEWER, QA, TRADING MONITOR | Own **no code**. They review, test and watch, and send fixes to the owner. QA may propose test-infrastructure changes to BACKEND. |

## Backend (`backend/app/`)

| Path | Owner | Notes |
| --- | --- | --- |
| `strategies/iron_fly/**` | XSP strategy | Includes `spy_settlement.py` (SPY only) and `expiry_evidence.py` (QQQ imports it: see Shared hotspots). |
| `strategies/qqq_credit_spread/**` | QQQ LIVE STRATEGY | |
| `strategies/base.py`, `strategies/registry.py` | BACKEND | Hotspot: every strategy registers here. |
| `strategies/{breakout,daily_anomaly,ema_crossover,ema_scalper,mean_reversion,rr_test}/` | BACKEND (proposed) | Legacy, not traded. Changes need an ARCHITECT design first (e.g. removal). |
| `broker/**` | BACKEND | `orders.py` index-option helpers are a hotspot. |
| `engine/**` | BACKEND | Kill switch, worker, recovery, reconciliation, order store, [pending #42] `trader_lock.py`. |
| `auth/**` | BACKEND | Host guard, connection routes. |
| `routers/allocation.py`, `dashboard.py`, `journal.py`, `system.py`, `ws.py` | BACKEND | |
| `routers/iron_fly.py` | XSP strategy (proposed) | Session history and halt controls of the flies. |
| `routers/qqq_spread.py` | QQQ LIVE STRATEGY (proposed) | |
| `routers/strategies.py` | Strategy section (proposed) | Generic Strategies contract; strategy-specific behaviour stays in the strategy package. |
| `services/fund_allocation.py` | BACKEND | `UNIT_CAPITAL` is a hotspot. |
| `services/alerts.py`, `journal.py`, `alpaca_status.py`, `alpaca_option_costs.py`, `backfill.py`, `market.py`, `market_stream.py`, `minute_archive.py`, `minute_store.py`, `history_cache.py` | BACKEND | |
| `services/chart_data.py` | CHART (proposed) | History built from git log: chart PRs only. |
| `services/strategy_controls.py`, `strategy_summary.py`, `strategy_positions.py`, `strategy_directory.py`, `strategy_performance.py`, `strategy_session.py` | Strategy section (proposed) | PR #29 "one contract per responsibility". |
| `services/backtest_*.py`, `bundled_backtests.py` | Strategy section (proposed) | Generic report plumbing. |
| `services/xsp_full_backtest.py`, `spy_research_report.py` | XSP strategy (proposed) | |
| `services/qqq_backtest_report.py` | QQQ LIVE STRATEGY (proposed) | |
| `marketdata/**`, `tastytrade/**`, `providers/**` | BACKEND | Shared data layer; strategies consume it. |
| `options/**` | BACKEND (proposed) | Mostly leftovers of the removed Options builder. |
| `backtest/**` | BACKEND (proposed) | Generic engine; `backtest/spy_iron_fly.py` → XSP strategy. |
| `db/base.py` | BACKEND | |
| `db/models.py` | BACKEND | Hotspot: strategy tables (`xsp_fly_sessions`, `qqq_spread_sessions`) are changed by the strategy owner, in a scheduled slot. |
| `config.py` | BACKEND | Hotspot: strategy owners add only their own `XSP_FLY_*` / `QQQ_SPREAD_*` fields. |
| `main.py` | BACKEND | Hotspot: lifespan tasks and router mounting. |
| `static.py` | BACKEND | |

## Backend scripts and tests

| Path | Owner | Notes |
| --- | --- | --- |
| `backend/scripts/xsp_*`, `fetch_xsp_alpaca_history.py`, `run_xsp_fly_backtest.py`, `run_spy_fly_backtest.py`, `refresh_spy_backtest.py`, `spy_research_days.py`, `backfill_spy_leg_detail.py` | XSP strategy (proposed) | Research and backtest refresh. Not the same as top-level `scripts/`. |
| `backend/scripts/refresh_qqq_backtest.py`, `qqq_backtest_days.py` | QQQ LIVE STRATEGY (proposed) | |
| `backend/scripts/` (rest: legacy research runners) | BACKEND (proposed) | |
| `backend/tests/__init__.py`, `_env_guard.py`, `conftest.py` | BACKEND | Hotspot: the test-safety guard (PR #16). Never weaken it. |
| `backend/tests/fly_fakes.py` | XSP strategy | Hotspot for anyone touching fly tests. |
| `backend/tests/test_*` | Owner of the module under test | |

## Frontend (`frontend/`)

| Path | Owner | Notes |
| --- | --- | --- |
| `src/components/charts/**`, `src/hooks/marketTicks.js` | CHART | |
| `src/components/StrategiesTab.jsx`, `StrategyDetail.jsx`, `StrategyCard.jsx`, `StrategyPnl.jsx`, `LiveStrategyPositions.jsx`, `strategyData.js`, `strategyUi.jsx`, `strategies.css`, `backtests/**` | FRONTEND (proposed; see Open questions) | The Strategy section session has also edited these (#29). |
| `src/App.jsx`, `api.js`, `main.jsx`, `operator.css`, `styles.css`, `hooks/useWebSocket.js` | FRONTEND | `App.jsx` and `api.js` are hotspots. |
| Every other `src/components/*` (Dashboard, Allocation, Calendar, Api, KillSwitch, banners, chips) | FRONTEND | |
| `src/redesign/`, `redesign.html`, `redesign-preview/` | FRONTEND | Sample data only. |
| `package.json`, `package-lock.json`, `vite.config.*` | FRONTEND | A lockfile change triggers `npm ci` on the live service at restart. |

## Repo root, ops and docs

| Path | Owner | Notes |
| --- | --- | --- |
| `scripts/` (`run_live.sh`, `run_web.sh`, `install_autostart.sh`, `uninstall_autostart.sh`, `install_spy_backtest_refresh.py`) | SYSTEM MAINTAINENCE | The installed copy of the launcher must come from an `origin/main` checkout. |
| `deploy/`, `docker-compose.yml`, `docs/cloud-deployment.md` | SYSTEM MAINTAINENCE | |
| LaunchAgent `com.tradingsystem.web`, the `-live` worktree, live restarts | SYSTEM MAINTAINENCE | Never 09:30–16:00 ET; user approval required. |
| `com.karan.spreadlive` (outside the repo) | **Nobody** | Never touched by any session. |
| `.claude/launch.json` | SYSTEM MAINTAINENCE (proposed) | Hotspot: a preview pointed at the real `.env` / DB trades (see #42). |
| `.gitignore` | SYSTEM MAINTAINENCE (proposed) | |
| `docs/architecture/**`, `docs/decisions/**` | ARCHITECT | |
| `docs/superpowers/specs/**`, `plans/**` | Author of each spec | New non-trivial specs get ARCHITECT review before build. |
| `README.md` | Shared, see below | Each section belongs to the owner of what it describes. |
| Branches, merges, PR state | VERSION CONTROL | |
| **Anything not listed here** (e.g. `backend/app/data/`, `frontend/OPERATOR_CONSOLE.md`, `generated_images/`, `chart-tools-sample.svg`) | Ask ARCHITECT before editing | ARCHITECT assigns it and updates this file. |

## Shared hotspots

Several owners' work lands in these files. Rules:

1. The **listed owner reviews** every change.
2. A non-owner edits only in a slot the PM schedules, one writer at a time.
3. A PR that touches a hotspot says so in its description.

| File | Owner | Why it's shared |
| --- | --- | --- |
| `backend/app/config.py` | BACKEND | Every strategy adds settings. |
| `backend/app/db/models.py` | BACKEND | Strategy session tables. |
| `backend/app/main.py` | BACKEND | Lifespan tasks (expiry monitors, snapshot) and routers. |
| `backend/app/strategies/registry.py` | BACKEND | Strategy list, one-time state resets. |
| `backend/app/services/fund_allocation.py` (`UNIT_CAPITAL`) | BACKEND | Strategy unit sizes. |
| `backend/app/broker/orders.py` (index-option helpers, `flatten_all`) | BACKEND | Fly stop and kill-switch behaviour. |
| `backend/app/broker/ledger.py` (expiry retirement) | BACKEND | XSP cash-settlement drop, SPY and QQQ evidence. |
| `backend/app/strategies/iron_fly/expiry_evidence.py` | XSP strategy | Imported by QQQ's `expiry.py`. |
| `backend/app/engine/recovery.py` | BACKEND | Calls both strategies' expiry reconcilers. |
| `backend/app/services/alerts.py` | BACKEND | Alert kinds added per strategy. |
| `backend/tests/__init__.py`, `conftest.py`, `fly_fakes.py` | BACKEND / XSP strategy | Every test run depends on them. |
| `frontend/src/App.jsx`, `frontend/src/api.js` | FRONTEND | Every tab and endpoint. |
| `.claude/launch.json` | SYSTEM MAINTAINENCE | Preview safety. |
| `README.md` | Per section | The most-edited file in the repo. |

## Open questions (for the PM)

1. **Strategy section scope.** Proposal: on the back end, it owns the Strategies-screen
   contracts (`services/strategy_*.py`, `services/backtest_*.py`,
   `routers/strategies.py`). The Strategies UI components stay with FRONTEND, which
   builds what the contract exposes. Alternative: the Strategy section also owns the
   Strategies UI components and backtest views, and FRONTEND keeps the shell and the
   other tabs. Either way, only one session may own each file.
2. **`services/chart_data.py`**: CHART (as proposed) or BACKEND?
3. **Legacy strategies, `options/` and legacy `backend/scripts/`**: keep them under BACKEND, or schedule a removal design?
4. **Strategy-specific routers, report services and scripts.** The base list gave BACKEND all routers. Proposal: a router, report service or `backend/scripts/` file that serves only one strategy goes to that strategy's session (`routers/iron_fly.py`, `routers/qqq_spread.py`, `services/xsp_full_backtest.py`, `spy_research_report.py`, `qqq_backtest_report.py`, and the strategy backtest scripts). BACKEND keeps the generic ones.
5. **`.claude/launch.json` and `.gitignore`** are not in the base list. Proposal: SYSTEM MAINTAINENCE, because the preview config is deploy safety.
