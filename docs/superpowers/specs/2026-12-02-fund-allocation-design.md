# Fund Allocation section: design

Status: proposed, 2026-12-02. Size: small feature (backend + one console tab).

## Intent

The user wants one place to split the portfolio between strategies by percentage, for
example 60/40, 50/50 or 20/80, fully editable. Each strategy's share is shown as its
allocated fund. **This first step is only the allocation itself.** How each strategy
sizes positions from its fund is a later discussion, so saving percentages must not
change any trade.

## Decisions (the user's)

- The portfolio total is the **live Alpaca account equity**, not a typed number.
- Separate allocation storage plus a **new Allocation tab** in the console (chosen over
  reusing `capital_allocation` or storing the splits in `.env`).

## Goals

- Show the live account equity, each strategy's percentage, its dollar amount at that
  equity, and what's unallocated.
- Let the user edit every percentage and save.

## Non-goals

- No change to any strategy's position sizing. SPY keeps sizing from its own strategy
  equity, and QQQ keeps reading `capital_allocation` dollars. That wiring is a later
  step.
- No allocation history, scheduling or rebalancing.

## Anti-goals (a failure even if it works)

- Saving an allocation changes a live trade size or touches `capital_allocation`.
- A broker outage hides or breaks the saved percentages.
- Percentages above 100% in total get saved.

## Approaches considered

1. **Chosen: new `fund_allocations` table, `/api/allocation` endpoints, new Allocation
   tab.** Independent of the strategy code, so it can't affect sizing until we wire it.
2. Reuse `strategy_state.capital_allocation`: rejected. QQQ reads it as dollars when it
   sizes, so storing a percentage there would change QQQ's trades immediately.
3. Store the splits in `backend/.env` settings: rejected. They can't be edited at runtime
   from the app, and that file holds credentials.

## Design

**Storage.** New SQLAlchemy model `FundAllocation` (table `fund_allocations`):
`strategy_key` (primary key, string), `percent` (float, 0-100), `updated_at`. It's
created by the existing `create_all` at startup, so no migration is needed. A strategy
without a row counts as 0%.

**Which strategies.** Those the app runs itself: `ready`, not archived, not an external
runner (today SPY 0DTE Iron Fly and QQQ credit spread). Coming-soon slots are left out.
A new strategy shows up automatically at 0%. Rows for strategies that are no longer
listed are ignored, not deleted.

**API** (behind the existing Host guard like every route):

- `GET /api/allocation` returns:
  ```json
  {"equity": 100000.0, "equity_available": true, "as_of": "<ET ISO time>",
   "strategies": [{"key": "spy_iron_fly", "name": "SPY 0DTE Iron Fly",
                   "percent": 60.0, "amount": 60000.0}, ...],
   "allocated_percent": 100.0, "unallocated_percent": 0.0,
   "unallocated_amount": 0.0}
  ```
  `equity` is the account's `equity` from Alpaca (`broker.account.balances()`
  `net_liquidation`). If Alpaca can't be read: `equity` and every `amount` are null,
  `equity_available` is false, and the percentages are still returned.
- `PUT /api/allocation` with body `{"allocations": {"<key>": <percent>, ...}}`:
  - Each value must be a number from 0 to 100 (decimals allowed; stored as given,
    rounded to 2 places).
  - Every key must be a listed strategy, else 422.
  - The total of the saved state (keys sent plus the existing rows not sent) must be
    ≤ 100 (with a 1e-9 tolerance), else 422 with the total in the message.
  - The write is one transaction (upsert), then it returns the same body as GET.
  - It writes a journal entry ("Fund allocation updated: SPY 60%, QQQ 40%") with
    category `action`.

**Console tab "Allocation".** Added to the sidebar next to Strategies.
- **Header:** "Account equity $100,000.00 (live)", or "—" with a short note when Alpaca
  is unavailable.
- **One row per strategy:** name, a percentage input (step 0.5, 0-100), and the live
  dollar amount, which recalculates as you type.
- **Footer:** allocated %, unallocated % and $, with a warning and a disabled Save while
  the total is over 100%. Save sends all rows. A success or error message follows.
- It refreshes equity when opened and after saving, with no fast polling.

**Not wired yet:** the response and the tab say plainly that allocations don't change
position sizing yet. The tab shows "Sizing still uses each strategy's own settings".

## Tests

- **API:**
  - GET with no rows returns 0% each.
  - GET with Alpaca stubbed to $100,000 and 60/40 rows returns 60k/40k and 0
    unallocated.
  - GET with Alpaca failing still returns the percentages, with null dollars.
  - PUT validation: >100 total, negative, >100 each, unknown key and coming-soon key
    are each 422.
  - A partial PUT keeps other rows and checks the combined total.
  - PUT writes a journal row.
  - A PUT leaves `strategy_state.capital_allocation` unchanged (the anti-goal).
- The frontend build passes. Browser check of the tab: edit, the over-100% state, save
  and refresh.

## Left to the builder

The exact file names, component styling (following the existing console CSS) and
rounding display (2 decimals for %, whole cents for $).
