# Fund Allocation and Position Sizing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Split the live Alpaca account equity between SPY and QQQ by percentage (an
Allocation tab), freeze each trading day's funds and position sizes in a 09:30 ET
snapshot, and make both strategies trade exactly those sizes.

**Architecture:** One backend service, `app/services/fund_allocation.py`, owns the
percentages, the formulas and the daily snapshot (get-or-create, unique per day). The
runners receive an injected `fund_fn(day)`, so backtests and tests keep a fixed fund.
The API is a new `/api/allocation` router. The console gets an Allocation tab, and the
Strategies sizing card shows fund and position.

**Tech Stack:** FastAPI, async SQLAlchemy (SQLite, `create_all`), pytest, React (Vite).

**Spec:** `docs/superpowers/specs/2026-12-02-fund-allocation-design.md`

## Global Constraints

- Base this branch on `main` **after PR #29 merges**: rebase `feat/fund-allocation`
  onto `origin/main` before Task 1. PR #29 provides `BaseStrategy.sizing(state)`,
  `strategy_directory`, and the `editable`-based 409 in `PUT /{key}/allocation`.
- **Listed strategies:** `strategy_positions.tracked(list_strategies())` (ready, not
  archived, not an external runner). Today that's `spy_iron_fly` and
  `qqq_credit_spread`.
- **Unit capital:** `spy_iron_fly` = 5000.0 (unit "fly"); `qqq_credit_spread` =
  1000.0 (unit "spread"). These are literal and NOT the env per-unit settings.
- **Position:** `floor(round(fund, 2) / unit_capital + 1e-9)`. Fund =
  `round(equity * percent / 100, 2)`.
- Percentages: each 0-100, stored rounded to 2 decimals, and the **total exactly 100
  (±0.01)** to save. **Default before the first save: 50/50**, with `saved=false`.
- **Snapshot:** 09:30 ET on trading days only (`services.market.regular_session_close(day)
  is None` means closed). One row per `session_date`. `source` is `"scheduled"` or
  `"on_demand"`.
- **Equity:** `broker.account.balances().get("net_liquidation")`. A missing,
  non-positive or failed read means "unavailable" and writes no row.
- **Skip copy:**
  - "fund snapshot unavailable: Alpaca equity not readable";
  - SPY "fund too small: $X < $5,000";
  - QQQ "fund too small: $X < $1,000" (X formatted `{:,.2f}`).
- SPY keeps the max-loss-per-fly skip ($1,000 = `max_daily_loss_per_contract`), the
  buying-power cap `floor(fund / max_loss)` and the daily-loss halt.
- Neither strategy reads `strategy_state.capital_allocation` any more. The column stays.
- Run backend tests from `backend/` with
  `DATABASE_URL=sqlite+aiosqlite:///$PWD/_t_<name>.db ../../../../.venv/bin/python -m pytest -q <tests> -p no:cacheprovider`.
  Never read any `.env` file.

## Review Focus

1. **Allocation saved after today's snapshot:** today's sizes must not change, and the
   next trading day uses the new split (Task 2 test).
2. **Two get-or-create calls at once:** the 09:30 task and SPY at 09:45 after a late
   start must give exactly one row, with the second caller reading the first's numbers
   (Task 2 test).
3. **Non-positive or missing equity from Alpaca** (the dict lacks `net_liquidation`,
   or it's 0): treat as unavailable, never as a $0 fund that silently sizes 0 (Task 2
   test).
4. **A strategy key in saved rows that's no longer listed:** ignore it in totals and
   snapshots; don't 500 (Task 1 test).
5. **SPY's snapshot position is larger than the fund's buying power** (e.g. 12 flies
   with max loss $600 on a $6,000 fund): cap at floor(fund / max_loss) and record both
   numbers (Task 4 test).

---

### Task 1: Allocation storage and formulas

**Files:**
- Modify: `backend/app/db/models.py` (add `FundAllocation`, `FundSnapshot`)
- Create: `backend/app/services/fund_allocation.py`
- Test: `backend/tests/test_fund_allocation.py`

**Interfaces:**
- Produces:
  - `UNIT_CAPITAL: dict[str, float]`, `UNIT_LABEL: dict[str, str]`
  - `def position_for(fund: float, unit_capital: float) -> int`
  - `def compute(equity: float, percents: dict[str, float]) -> dict[str, dict]`: per
    key `{"percent", "fund", "position", "unit", "per_unit"}`
  - `def listed_keys() -> list[str]` (registry order)
  - `async def get_percents() -> tuple[dict[str, float], bool]`: (percent per listed
    key, saved). The default is an even split, 50/50 for two, when no listed key has a
    row.
  - `class AllocationError(ValueError)`
  - `async def save_percents(percents: dict[str, float]) -> dict[str, float]`: raises
    `AllocationError` on bad input
- Models:
  - `FundAllocation(strategy_key: str PK, percent: float, updated_at: datetime)`,
    table `fund_allocations`.
  - `FundSnapshot(id PK, session_date: date unique, equity: float, taken_at: datetime,
    allocations: JSON, source: str)`, table `fund_snapshots`.

- [ ] **Step 1: Write failing tests** in `test_fund_allocation.py`:
  - `test_position_floors`:
    - `position_for(4999.99, 1000) == 4`
    - `position_for(5000.0, 5000) == 1`
    - `position_for(4999.99, 5000) == 0`
    - `position_for(40000, 1000) == 40`
    - `position_for(0, 1000) == 0`
  - `test_compute_60_40`: `compute(100000, {"spy_iron_fly": 60, "qqq_credit_spread":
    40})` gives spy `{"percent": 60, "fund": 60000.0, "position": 12, "unit": "fly",
    "per_unit": 5000.0}` and qqq fund 40000.0, position 40.
  - `test_default_is_even_split_unsaved`: an empty table gives
    `({"spy_iron_fly": 50.0, "qqq_credit_spread": 50.0}, False)`.
  - `test_save_requires_exactly_100`: `save_percents({"spy_iron_fly": 60,
    "qqq_credit_spread": 30})` raises `AllocationError`, and the message contains
    "90.00".
  - `test_save_rejects_missing_unknown_and_out_of_range`: each of these raises:
    - missing qqq;
    - an extra `"strategy_2"` (coming soon);
    - `-1`;
    - `100.5`.
  - `test_save_then_get`: save 70/30, then `get_percents()` gives `({..70.0, ..30.0},
    True)`.
  - `test_unlisted_saved_row_is_ignored`: insert a row for `"xsp_iron_fly"` at 50, save
    60/40, and `get_percents()` has only the listed keys.

- [ ] **Step 2: Run them; expect import errors.**
  `... pytest -q tests/test_fund_allocation.py`

- [ ] **Step 3: Implement the models and the functions above.** `save_percents`:
  - Every listed key must be present.
  - No other keys are allowed (an unknown or unlisted key is an error).
  - Each value must be a finite number from 0 to 100.
  - The total must be 100 ±0.01.
  - Upsert all listed keys in one `session_scope()`.
  - Return the stored values, rounded to 2 decimals.

- [ ] **Step 4: Run the tests; expect PASS.**

- [ ] **Step 5: Commit** "feat(allocation): store per-strategy fund percentages and the sizing formulas".

### Task 2: Daily snapshot and the 09:30 task

**Files:**
- Modify: `backend/app/services/fund_allocation.py`
- Modify: `backend/app/main.py` (lifespan: start `run_snapshot_scheduler()` next to the
  other `asyncio.create_task(...)` calls and cancel it on shutdown the same way)
- Test: `backend/tests/test_fund_snapshot.py`

**Interfaces:**
- Consumes: Task 1.
- Produces:
  - `async def read_equity() -> float | None`
  - `@dataclass(frozen=True) class FundSizing: snapshot_date: date; equity: float;
    percent: float; fund: float; position: int; unit: str; per_unit: float`
  - `async def snapshot_for(day: date, *, source: str = "on_demand") -> dict | None`:
    the row as a dict (`session_date`, `equity`, `taken_at`, `allocations`, `source`),
    or None when the market is closed that day or equity is unavailable
  - `async def fund_sizing(key: str, day: date) -> FundSizing | None`
  - `async def today_snapshot(day: date) -> dict | None`: read-only (never creates)
  - `async def run_snapshot_scheduler(now_fn=None, sleep=asyncio.sleep) -> None`

- [ ] **Step 1: Write failing tests** (monkeypatch `fund_allocation.read_equity` and
  `services.market.regular_session_close`):
  - `test_snapshot_created_once`: equity 100000 with default 50/50 gives allocations
    spy fund 50000 position 10, and qqq 50000 position 50. A second call returns the
    same `taken_at` without reading equity again (assert the read count is 1).
  - `test_concurrent_get_or_create_one_row`: two concurrent `snapshot_for(day)` calls
    with equity 100000 and then 90000 (the second read is slower) leave one row in
    `fund_snapshots`, and both callers return equal `equity`.
  - `test_allocation_change_after_snapshot_keeps_today`:
    1. Snapshot at 50/50.
    2. Save 80/20.
    3. `snapshot_for(today)` is unchanged.
    4. `snapshot_for(tomorrow)` uses 80/20.
  - `test_equity_unavailable_writes_nothing`: `read_equity` returns None, giving
    `snapshot_for(...) is None` and 0 rows. Separately, `balances()` returning `{}` or
    `{"net_liquidation": 0}` gives `read_equity() is None`.
  - `test_holiday_no_snapshot`: `regular_session_close` returns None, so the result is
    None and no row is written.
  - `test_today_snapshot_is_read_only`: with no row, `today_snapshot(day)` is None
    and leaves 0 rows.
  - `test_fund_sizing_for_key`: gives `FundSizing(position=10, fund=50000.0, unit="fly",
    ...)` for spy.
  - `test_scheduler_takes_at_0930_and_retries`: with a fake clock and a fake sleep, the
    first equity read fails and the second succeeds. One row is written with
    `source="scheduled"` at or after 09:30 ET, with no row before 09:30.

- [ ] **Step 2: Run them; expect failures.**

- [ ] **Step 3: Implement.** `snapshot_for`:
  1. Return the existing row if there is one.
  2. Otherwise check the calendar, read equity, take `get_percents()` and `compute()`.
  3. Insert, catching `IntegrityError` and re-reading the winner's row.

  Scheduler loop:
  - sleep until 09:30 ET on the next trading day;
  - call `snapshot_for(day, source="scheduled")` every 60 s until it returns a row or
    the day's close passes;
  - log a warning once per failed day.

- [ ] **Step 4: Run them; expect PASS.**

- [ ] **Step 5: Commit** "feat(allocation): daily 09:30 fund snapshot, get-or-create, unique per day".

### Task 3: `/api/allocation`

**Files:**
- Create: `backend/app/routers/allocation.py`
- Modify: `backend/app/main.py` (`app.include_router(allocation_router)`)
- Test: `backend/tests/test_allocation_api.py`

**Interfaces:**
- Consumes: Tasks 1–2.
- Produces:
  - **`GET /api/allocation`** returns:
    - `equity: float|null`, `equity_available: bool`, `as_of` (ET ISO);
    - `saved: bool`;
    - `strategies: [{key, name, percent, fund_now, position_now, unit, per_unit}]`;
    - `total_percent`;
    - `today: <snapshot dict>|null`, `next_snapshot_at` (ET ISO of the next 09:30
      trading day).
  - **`PUT /api/allocation`** takes `{"allocations": {key: percent}}`. It returns the
    GET body plus `"applies_from": "next snapshot"`, or 422 with the
    `AllocationError` text.

- [ ] **Step 1: Write failing tests** with `TestClient(app)`:
  - `test_get_default`: `saved` is false, percents are 50/50, and with `read_equity`
    stubbed to 100000, `fund_now` 50000 and `position_now` 10 and 50.
  - `test_get_equity_down`: with a None read, `equity_available` is false, every
    `fund_now`/`position_now` is null, and the percents are still present.
  - `test_put_validates`:
    - 60/30 gives 422 with "90.00" in the detail;
    - an unknown key gives 422;
    - 60/40 gives 200 with `saved` true.
  - `test_put_writes_journal`: after a PUT, a `LogEntry` with category `action`
    contains "Fund allocation updated".
  - `test_put_does_not_touch_capital_allocation`: the QQQ `StrategyState.capital_allocation`
    is unchanged after the PUT.
  - `test_today_snapshot_in_get`: after `snapshot_for(today)`, the GET `today.equity`
    matches.
  - `test_host_guard_applies`: a request with `Host: evil.example` gets 400.

- [ ] **Step 2: Run them; expect 404s.**

- [ ] **Step 3: Implement the router** with a Pydantic body `{"allocations":
  dict[str, float]}`. The journal message lists the strategy names with percents, e.g.
  "Fund allocation updated: SPY 0DTE Iron Fly 60%, QQQ … 40%".

- [ ] **Step 4: Run them; expect PASS.**

- [ ] **Step 5: Commit** "feat(allocation): GET/PUT /api/allocation".

### Task 4: SPY sizes from the snapshot

**Files:**
- Modify: `backend/app/strategies/iron_fly/logic.py` (add `size_from_position`)
- Modify: `backend/app/strategies/iron_fly/runner.py` (`__init__` gains `fund_fn=None`;
  `_plan` sizing block around `equity = float(await self.equity_fn() ...)`)
- Modify: `backend/app/strategies/iron_fly/strategy.py` (`build_runner` passes
  `fund_fn`; `sizing()` reports the fund)
- Test: `backend/tests/test_spy_fund_sizing.py`

**Interfaces:**
- Consumes: `fund_allocation.fund_sizing`, `FundSizing`.
- Produces:
  - `def size_from_position(position: int, fund: float, max_loss: float, *,
    max_daily_loss_per_contract: float) -> Sizing`. It's the existing `Sizing`
    dataclass: `quantity`, `reason`, `by_equity` = position, `by_buying_power`.
  - `IronFlyRunner(..., fund_fn: Callable[[date], Awaitable[FundSizing | None]] | None
    = None)`.

- [ ] **Step 1: Write failing tests:**
  - `test_size_from_position`:
    - (12, 60000, 600) gives quantity 12;
    - (12, 6000, 600) gives quantity 10, capped by buying power with `by_buying_power`
      10;
    - (0, 4000, 600) gives 0 with reason "fund too small: $4,000.00 < $5,000";
    - (3, 15000, 1200) gives 0 with the max-loss reason (the existing text).
  - `test_runner_uses_fund_fn`, using the existing SPY runner test fixtures (see
    `tests/test_spy_fly_runner.py` / `tests/fly_fakes.py`):
    - a `fund_fn` returning `FundSizing(position=3, fund=15000, ...)` gives a plan
      `qty == 3`;
    - the session `reconciliation["fund"]` records `{snapshot_date, equity, percent,
      fund, position}`.
  - `test_runner_fund_unavailable_retries_then_skips_with_alert`: a `fund_fn` returning
    None gives a non-permanent "fund snapshot unavailable" reason. After the grace
    window the session is skipped with that reason, and one alert with kind
    `spy_fly_fund` is sent.
  - `test_runner_without_fund_fn_unchanged`: the backtest path (`fund_fn=None`) still
    sizes from `equity_fn` with `size_flies` (the existing tests cover it, so just run
    them).
  - `test_daily_loss_limit_scales_with_snapshot_flies`: 3 flies gives
    `_daily_loss_limit == 3000`.
  - `test_strategy_sizing_reports_fund`:
    - `SpyIronFlyStrategy().sizing(state)` with a snapshot today gives `method ==
      "fund_allocation"`, `editable is False`, `amount == fund`, `units == position`,
      `basis == "today"`;
    - with no snapshot but live equity, `basis == "projected"`;
    - with equity down, `amount is None`.

- [ ] **Step 2: Run them; expect failures.**

- [ ] **Step 3: Implement.**
  - **`_plan`:** when `self.fund_fn` is set:
    - `f = await self.fund_fn(d)`;
    - if `f is None`, return `None, "fund snapshot unavailable: Alpaca equity not
      readable", False`;
    - else `sz = L.size_from_position(f.position, f.fund, max_loss_est, ...)` with
      `equity = f.fund`, and add `"fund": asdict(f)` (dates as ISO) to the plan.
  - **Session record:** persist `plan["fund"]` into the session's `reconciliation`
    JSON under `"fund"` when the session row is created in `_enter`.
  - **Alert:** where a non-permanent reason turns into the final skip after the grace
    window, if the reason starts with "fund snapshot unavailable", send `await
    self._alert(f"{self._alert_prefix}_fund", reason)` once.
  - **`sizing()`:** use `fund_allocation.snapshot_for` only to *read* today's row
    (`fund_allocation.today_snapshot`, from Task 2). When there's no row, use a live preview
    (`read_equity()` + `compute`). Never create a snapshot from a GET.

- [ ] **Step 4: Run** `tests/test_spy_fund_sizing.py`, plus the existing
  `test_spy_fly_runner.py`, `test_iron_fly_sim.py`, `test_iron_fly_alpaca.py` and
  `test_spy_fly_backtest.py`. Expect all PASS.

- [ ] **Step 5: Commit** "feat(spy-fly): size from the daily fund snapshot; keep the max-loss and buying-power checks".

### Task 5: QQQ sizes from the snapshot, with no contract cap

**Files:**
- Modify: `backend/app/strategies/qqq_credit_spread/runner.py` (`__init__` gains
  `fund_fn=None`; the sizing block at `capital = float(await self.capital_fn() ...)`)
- Modify: `backend/app/strategies/qqq_credit_spread/strategy.py` (`build_runner`
  passes `fund_fn`; `sizing()` reports the fund; the `_capital` use goes away)
- Modify: `backend/app/config.py:119` (comment: the cap applies only to the legacy
  `capital_fn` path used by tests and replays)
- Test: `backend/tests/test_qqq_fund_sizing.py`

**Interfaces:**
- Consumes: `fund_allocation.fund_sizing`, `today_snapshot`, `FundSizing`.
- Produces: `QqqSpreadRunner(..., fund_fn=None)`. When it's set, quantity =
  `f.position` with no `max_contracts` cap, and `data["fund"] = {snapshot_date, equity,
  percent, fund, position}`.

- [ ] **Step 1: Write failing tests** with the existing QQQ runner fakes (see
  `tests/test_qqq_spread_runner.py`):
  - `test_qqq_trades_snapshot_position_uncapped`: a fund of 40000 and position 40 give
    an order quantity of 40 with `max_contracts=1` in params.
  - `test_qqq_fund_too_small_skips`: position 0 and fund 800 give `skipped` with
    reason "fund too small: $800.00 < $1,000".
  - `test_qqq_fund_unavailable_skips_with_alert`: None gives `skipped` with "fund
    snapshot unavailable: Alpaca equity not readable", and one alert.
  - `test_qqq_sizing_reports_fund`: same shape as SPY's (`method "fund_allocation"`,
    `editable False`, `basis` today/projected).
  - `test_qqq_allocation_put_refused`: `PUT /api/strategies/qqq_credit_spread/allocation`
    gives 409 (PR #29's editable gate, now false).

- [ ] **Step 2: Run them; expect failures.**

- [ ] **Step 3: Implement.** The fund path replaces the capital and ladder lines when
  `fund_fn` is set, and leaves the `capital_fn` path untouched otherwise.

- [ ] **Step 4: Run** `tests/test_qqq_fund_sizing.py` and
  `tests/test_qqq_spread_runner.py`, plus any QQQ backtest tests. Expect PASS.

- [ ] **Step 5: Commit** "feat(qqq-spread): size from the daily fund snapshot, no contract cap".

### Task 6: Console: Allocation tab and Strategies display

**Files:**
- Create: `frontend/src/components/AllocationTab.jsx`
- Modify: `frontend/src/App.jsx` (`NAV_LABELS`: insert `Allocation: "Allocation"`
  after `Strategies`, and render `<AllocationTab />` when `tab === "Allocation"`)
- Modify: `frontend/src/api.js` (`getAllocation()`, `saveAllocation(allocations)`)
- Modify: `frontend/src/components/StrategyDetail.jsx` (`SizingCard`: a
  `method === "fund_allocation"` branch) and `strategyData.js` (helper
  `fundSizing(detail)`)
- Modify: `frontend/src/components/StrategiesTab.jsx` (list row: "Fund $X ·
  N flies/spreads (today|projected)")
- Modify: `README.md` (short "Fund allocation" section)

**Interfaces:** Consumes the Task 3 and Task 4/5 response shapes above.

- [ ] **Step 1: Build `AllocationTab`.**
  - **Header:** "Account equity $X (live)", or "—" with "Alpaca equity unavailable",
    plus "Today's snapshot HH:MM ET · equity $Y" or "Next snapshot {next_snapshot_at}".
  - **Rows:** name, a number input (0-100, step 0.5), "Fund now $" and "Position now
    N unit(s)", and today's frozen fund and position when `today` exists.
  - **Footer:** "Total N%". Save is disabled unless the total is 100 ±0.01, with a red
    note "Must total 100%".
  - **Copy:** a muted line, "Changes apply from the next trading morning's 09:30
    snapshot." A "Default 50/50 — not saved yet" badge shows while `saved` is false.
  - Fetch on mount and after a save, with no polling.
- [ ] **Step 2: Add the `SizingCard` fund branch:** "Fund $X" and "Position N flies
  (today)" or "(projected)", plus "Set percentages on the Allocation tab" with a button
  that switches to that tab.
- [ ] **Step 3: Run** `npm run build` (from `frontend/`). Expect a successful build.
- [ ] **Step 4: Browser check:**
  - Run the dev server via `.claude/launch.json` (a throwaway backend DB; never the
    live server).
  - Open Allocation and set 70/30: the dollar amounts update and Save is enabled.
  - Set 70/20: Save is disabled and the note shows.
  - Save 60/40 and reload: it persists.
  - The Strategies list and the SPY/QQQ detail show fund and position.
  - Take a screenshot.
- [ ] **Step 5: Commit** "feat(console): Allocation tab; strategies show fund and position".

### Task 7: Whole-suite check

- [ ] **Step 1: Run the full backend suite**
  (`... pytest -q tests -p no:cacheprovider`). Expect 0 failures.
- [ ] **Step 2: Grep:** `grep -rn "capital_allocation" backend/app/strategies` shows
  no reads in SPY or QQQ code paths.
- [ ] **Step 3: Push the branch and open the PR** against `main`, with the spec link
  and the "first trading morning after deploy sizes at the saved split (default 50/50)"
  warning. Then route it to VERSION CONTROL via the PM. No merge or restart.
