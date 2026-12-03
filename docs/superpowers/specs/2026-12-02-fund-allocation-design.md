# Fund Allocation and position sizing: design

Status: proposed, 2026-12-02. Size: a project (backend storage + daily snapshot +
both strategies' sizing + a console tab + Strategies display).

## Intent

The user wants to split the account between strategies by percentage (for example
60/40, 50/50 or 20/80), with everything editable. Each strategy treats its share as
its fund and sizes its trades from that fund. In the user's words:

- Total account equity = QQQ fund + SPY fund.
- QQQ position = floor(QQQ fund / 1000) spreads.
- SPY position = floor(SPY fund / 5000) flies.
- The position is decided every morning before taking a position.
- The Strategies section displays the position size and the QQQ or SPY fund amount.

## Decisions (the user's)

1. The total is the **live Alpaca account equity**, not a typed number.
2. Allocations are kept in **their own storage**, with a **new Allocation tab** (not
   `capital_allocation`, not `.env`).
3. The funds add up to the whole account: **the percentages must total exactly 100%**.
4. The sizing formulas are as above, rounded **down (floor)**: a strategy never sizes
   past its fund.
5. **QQQ's 1-contract testing cap is removed.**
6. **One morning snapshot.** Equity is read once each trading morning, and both
   strategies trade that day's funds and sizes from it (chosen over each strategy
   reading equity at its own entry time).

## Goals

- Edit the allocation percentages in one place (the Allocation tab).
- Each trading morning, freeze that day's equity, funds and position sizes.
- SPY and QQQ trade exactly the snapshot's position size.
- Show each strategy's fund and today's position size on the Strategies screen (and
  on the Allocation tab).

## Non-goals

- No intraday re-sizing. An allocation change takes effect at the next trading
  morning's snapshot.
- No per-strategy P&L pots. A strategy's fund is its percentage of the whole
  account's equity, so one strategy's results affect the others' next-day funds.
  The user accepted this by choosing live account equity.
- No new sizing rules beyond the two formulas. No allocation history UI beyond the
  stored daily snapshots.

## Anti-goals (a failure even if it works)

- A strategy trades a size that differs from that day's snapshot, or trades without
  a snapshot.
- A snapshot is taken twice for one day with different numbers, or one strategy uses
  a different snapshot than the other.
- SPY's existing safety checks are bypassed: max loss per fly ≤ $1,000, flies never
  more than the money covers, and the daily-loss halt at $1,000 per fly.
- An Alpaca outage leads to a guessed size.

## Approaches considered

- **Sizing time:** one 09:30 snapshot (**chosen**) vs each strategy reading live
  equity at its own entry. The snapshot makes the funds add up to one equity figure
  and gives both strategies the same basis. The cost is a scheduled step, which is
  covered by "get or create", below.
- **Storage:** a new table (**chosen**) vs reusing `capital_allocation`, whose
  meaning QQQ reads as dollars today, vs `.env`, which can't be edited at runtime and
  holds credentials.

## Design

### Allocation storage

- **Table:** new model `FundAllocation` (table `fund_allocations`) with
  `strategy_key` (PK), `percent` (float, 0-100, 2 decimals) and `updated_at`. It's
  created by the existing `create_all`.
- **Listed strategies:** those the app runs itself: ready, not archived, not an
  external runner (today SPY and QQQ). A strategy with no row counts as 0%.
- **Default before the user saves:** SPY 50% / QQQ 50%. Builder note: there must be
  a valid 100% state, or no strategy can size. Until saved, the tab shows "default
  50/50 — not saved yet".

### Daily snapshot

- **Table:** new model `FundSnapshot` (table `fund_snapshots`), one row per trading
  day (`session_date` unique). It holds:
  - `equity` (the Alpaca account `equity` read for it), `taken_at`;
  - `allocations` (JSON: per key `{percent, fund, position, unit, per_unit}`);
  - `source` (`"scheduled"` or `"on_demand"`).
- **Get or create** (`snapshot_for(day)`):
  - It returns the day's row if one exists. Otherwise it reads equity and the current
    percentages, computes, and inserts.
  - The unique constraint plus re-reading after a conflict means two callers can
    never write different snapshots for one day.
- **When it's taken:** a background task takes it at **09:30 ET** each trading day
  (exchange calendar; no snapshot on holidays). Each strategy also calls get-or-create
  right before sizing, so a late or missed 09:30 run still yields exactly one snapshot
  (`source="on_demand"`).
- **Formulas:**
  - fund = equity × percent / 100.
  - QQQ position = floor(fund / 1000); SPY position = floor(fund / 5000).
  - Floor is applied to the cent-rounded fund, with a 1e-9 tolerance so $5,000.00
    gives exactly 1.
  - Store the fund to the cent.
- **Equity unavailable** (Alpaca read fails or returns no equity): no row is
  written. The scheduled task retries every minute. A strategy that needs sizing
  retries within its existing entry grace window, then skips the day with an alert
  ("fund snapshot unavailable: Alpaca equity not readable").
- **Percentages must total 100%** to save, so a snapshot always covers the whole
  account. A strategy at 0% gets position 0.

### Strategy sizing changes

**SPY iron fly:**
- Sizing equity becomes the snapshot fund, replacing starting equity + realized P&L.
- The flies come from the snapshot's position, replacing floor(equity / 5,000) with
  its minimum of 1.
- **Unchanged and still applied after it:**
  - skip if max loss per fly > `max_daily_loss_per_contract` ($1,000);
  - cap at floor(fund / max loss), so flies are never more than the fund covers;
  - the daily-loss halt at $1,000 × flies.
- A position of 0 skips the day ("fund too small: $X < $5,000").
- **Builder note:** `size_flies` keeps its checks, and its by-equity count is replaced
  by the snapshot position.

**QQQ credit spread:**
- Capital becomes the snapshot fund, replacing `capital_allocation` dollars.
- Quantity becomes the snapshot position, replacing the $500 first-spread ladder.
- The `max_contracts` cap is removed.
- A position of 0 skips the day ("fund too small: $X < $1,000").

**Both:**
- Record in the day's session data: `{snapshot_date, equity, percent, fund,
  position}`.
- Their sizing hooks report `method: "fund_allocation"` and are not editable on the
  Strategies screen. `PUT /{key}/allocation` refuses them with 409 ("set percentages
  on the Allocation tab").
- `capital_allocation` is no longer read by either strategy. The column stays.

### API (behind the existing Host guard)

- **`GET /api/allocation`:**
  - live equity (`equity_available`);
  - each strategy's `percent`, `fund_now` and `position_now` (at live equity, a
    preview);
  - `saved` (false while on the default);
  - `today` (today's snapshot row, or null) and `next_snapshot_at`.
- **`PUT /api/allocation`** `{"allocations": {key: percent}}`:
  - every listed strategy must be present, each 0-100, and the total exactly 100
    (±0.01), else 422 with the total;
  - it upserts in one transaction and writes a journal `action` entry;
  - the response says the change applies from the next snapshot.
- **Strategies screen data** (`/api/strategies` and the detail route), per
  strategy: `fund` and `position`. They come from today's snapshot once it exists
  ("today"); before 09:30, from a live preview ("projected"), labelled as such.

### Console

**Allocation tab** (sidebar, next to Strategies):
- **Header:** live account equity, plus today's snapshot (time, equity) or "next
  snapshot 09:30 ET".
- **One row per strategy:** a percentage input, the fund and position at live equity,
  and today's frozen fund and position when the snapshot exists.
- **Footer:** the total %. Save is enabled only at exactly 100%, and a note says
  changes apply from the next trading morning.

**Strategies section:** show "Fund $X" and "Position N spreads/flies (today)" or
"(projected)" for SPY and QQQ, replacing the allocation input on QQQ's page.

## Tests

- **Snapshot:**
  - formulas and floor rounding (e.g. $4,999.99 → 4 QQQ, $4,999.99 → 0 SPY,
    $5,000 → 1 SPY, $40,000 → 40 QQQ);
  - one row per day under concurrent get-or-create;
  - no row and a skip with an alert when equity fails;
  - holidays take no snapshot;
  - an allocation edit after the snapshot doesn't change today's row.
- **API:** the exactly-100% rule, missing or unknown keys, the default 50/50 with
  `saved=false`, and a journal entry on save.
- **SPY:**
  - flies = the snapshot position;
  - the max-loss skip and the buying-power cap still apply;
  - position 0 skips;
  - the daily-loss limit scales with flies.
- **QQQ:** quantity = the snapshot position with no cap at 1 (e.g. a $40k fund trades
  40); position 0 skips.
- **Strategies routes:** they show fund and position, "projected" before the snapshot
  and "today" after it.
- **Existing suites pass.** Browser check of the Allocation tab and the Strategies
  display.

## Dependencies and rollout

- Build on top of PR #29 (Strategies architecture). It changes the same strategy
  sizing hooks and routes, so start after it merges.
- Deploy through the usual merge, then a restart outside market hours.
- The first trading morning after deploy takes the first snapshot from whatever
  percentages are saved (or the 50/50 default).

## Calls made in writing this (check these)

- The default before the first save is 50/50, and nothing trades without a valid
  100% state.
- The snapshot is taken at 09:30 ET, and strategies get-or-create it, so a late job
  can't block trading.
- SPY keeps its safety checks after the snapshot position: the $1,000 max loss per
  fly, the buying-power cap and the daily-loss halt. They can lower the traded size,
  never raise it.
- The formulas use literal $1,000 and $5,000, not the env-configurable per-unit
  settings.
- Alpaca's 09:30 equity is taken as is, even when yesterday's SPY expiration hasn't
  posted yet (paper can post the next morning). The marks then sit near settlement
  value, so the difference is small. SPY already skips while an earlier session is
  unreconciled.
- The sizing source stays injectable into both runners, like today's `equity_fn` /
  `capital_fn`. The SPY backtest replay and the tests keep a fixed fund and never
  call live Alpaca.

## Left to the builder

File and module names, the scheduler mechanism (an asyncio task in the app lifespan,
like the existing background tasks), UI styling following the console CSS, and the
exact alert wording.
