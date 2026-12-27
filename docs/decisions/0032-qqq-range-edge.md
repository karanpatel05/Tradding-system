# ADR-0032: QQQ range-edge, a second QQQ spread beside today's

Status: **Approved to build, switched off** by the user (2026-12-27, via the PM: "build QQQ 1$ range edge
[strategy] and make it off by default"); not built. Only the user switches it on. · Code read at `main` 313fde2.

**Names:** "main" is today's QQQ spread (`qqq_credit_spread`). "Range-edge" is the new one (`qqq_range_edge`).

## Context

The user wants the range-edge spread from the Backtests tab traded beside main. It is the same trade (first-hour
direction, 10:30 entry, $1 wide, held to expiry), with a different short strike: the first hour's low, rounded down,
for puts, or its high, rounded up, for calls.

Both always trade the same side of the same expiry. On about 1 day in 6 of 717 past days they would share an option
contract. Alpaca holds one net position per contract, so shared contracts would leave no way to tell whose fill,
expiry or delivered share is whose. Tests on made-up days showed that **main's own records would break too.**

Range-edge collects a small credit, so its result depends on a cent or two of price. No past quotes exist for its
strikes.

## Decision

### 1. Two strategies that never share a contract

- **The distance rule:** range-edge's short strike is always at least **two strikes further out** than main's. If its
  own rule gives less, it uses main's strike plus two. Main never changes.
- **Main's strikes come from main's saved signal.** Range-edge waits while main's day is pending or entering without
  one. It works them out itself only when main's day is finished without a signal, or when main has no row a few
  seconds after its late-start limit.
- **A second lock:** before its first order of the day, range-edge reads the account. If a position or an order exists
  on either of its contracts, or the read fails, it sends nothing, tries again until 15:00 and alerts.

Each contract then has one owner. Fees, fills, Alpaca's early closing, expiry and delivered shares follow from it.

**Rejected:** letting them share a contract (it rests on unpublished Alpaca rules and changes main's booking), and
one worker for both (it rewrites the code that trades real money).

### 2. Off by default

- After any release it is **off, with a cap of 0 and 0% of the money.** Today's code would give a new strategy a cap
  of 1 when none is saved, and an equal share when no shares are saved. Range-edge's fallback is 0 for both, always.
- It stays off after every restart, upgrade or rollback until the user switches it on.
- **While it is off** its worker doesn't run. It can't send an order, reserve money or make a request to Alpaca.
- **The switch refuses, and says why, until all of these are in the running version:** a day interrupted during the
  entry is booked; a part-filled entry is recorded as it fills; Emergency stop covers range-edge; and the recorded
  days show that main's requests to Alpaca are unchanged.
- It also refuses while its cap or its share of the money is 0.

### 3. Main always comes first

- Range-edge starts when main's entry has finished, or at 10:31:00.
- **While main's entry isn't finished,** range-edge sends only if the buying power covers its own largest loss and
  main's, for every spread main hasn't recorded as filled. Main frees its money for a moment each time it re-prices.
- It reads its orders half as often as main, and slows down after any "too many requests" reply in the app.
- **A limit for both together** can be saved on the dashboard. Range-edge gets what main's size leaves of it. It never
  reduces main. With none saved, main's own cap is used.

### 4. Emergency stop

- It closes both, contract by contract, short legs first, and only what the app opened.
- Today it sells delivered shares and books prices only for main's key. That is fixed for every QQQ strategy before
  range-edge can be switched on.
- Switching one off stops its new entries. An open spread is still managed and held to expiry.
- At most one of the two can end between its strikes. If both ever show delivered shares for the same day, the app
  books neither and alerts.

### 5. A record of real prices, without orders

A small read-only task records range-edge's strikes and quotes each trading day, **while the strategy is off.** The
user sees real prices before deciding.

- It has no order code and makes no request to Alpaca. A test checks both.
- It starts after main has sent its first order, or main's day is over, and asks for no candles.
- It compares the credit it could have taken with the price the backtest uses. **2 cents or less on average is good;
  more than 3 is a reason not to switch it on.** This needs at least 10 trading days. They can show the price, not
  whether the strategy makes money.

## Phases

After the order-routing removal, the two QQQ fixes and the settings protection. One trading-path change per restart,
each with a review, the full suite, a rehearsal and the user's OK.

| # | What | Who | Size | Trading path? |
| --- | --- | --- | --- | --- |
| 1 | The strike rule as a pure function, and the price record | XSP strategy, reviewed by QQQ LIVE; the rule checked by Strategy section | Small | No |
| 2 | Every place that names main's key works for a list of QQQ strategies, with only main in it. Emergency stop included | BACKEND | Medium | **Yes** |
| 3 | The strategy itself, switched off, with the switch refusing | QQQ LIVE; caps and shares by BACKEND | Medium | **Yes** |
| 4 | The card, the limit for both, Journal, Calendar and chart | FRONTEND | Medium | No |
| 5 | The proof: both strategies on recorded days. Then the "not ready" refusal is removed | QQQ LIVE, BACKEND | Small | **Yes** |

After phase 5 it is finished and switched off.

**Rollback:** never to a version that doesn't know range-edge while it holds a spread or shares, or has an unbooked
day. That version wouldn't manage them.

## Consequences

- The two mostly lose on the same days, so range-edge adds risk rather than spreading it.
- Shares that the account can't carry can make Alpaca lock QQQ options for a time. That would stop both.
- A fault in the shared QQQ code reaches both. The recorded days are the protection.
- How Alpaca pairs two open spreads when it closes early isn't published. Booking goes by contract, so it doesn't
  depend on the pairing.

## Where in the code

`strategies/qqq_credit_spread/` (one runner, two instances), `broker/ledger.py`, `engine/kill_*.py`,
`engine/recovery.py`, `broker/account_mode.py`, `services/strategy_caps.py`, `services/fund_allocation.py`.
