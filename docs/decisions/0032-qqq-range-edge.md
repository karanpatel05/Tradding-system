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
- **Main's strikes are used only once they can't change:** when main's day is `entering` or later, or finished. While
  it is `pending`, range-edge waits, **even if a signal is saved.** After a restart, a pending day works its signal out
  again and may replace it.
- Range-edge works main's strikes out itself only when main's day is finished without a signal, or when main has no row,
  its late-start limit has passed **and its worker isn't running.** A running worker can still save its day late, so
  range-edge then waits.
- **A second lock:** before every order that starts anew (section 3), range-edge reads the account. If a position or an order that isn't
  range-edge's own exists on either of its contracts, or the read fails, it sends nothing, tries again until 15:00 and alerts.

Each contract then has one owner. Fees, fills, Alpaca's early closing, expiry and delivered shares follow from it.

**Rejected:** letting them share a contract (it rests on unpublished Alpaca rules and changes main's booking), and
one worker for both (it rewrites the code that trades real money).

### 2. Off by default

- After any release it is **off, with a cap of 0 and 0% of the money.** Today's code would give a new strategy
  a cap of 1 when none is saved, **no cap at all if its key isn't listed,** and an equal share when no shares are saved.
  Range-edge's fallback is 0 for both, always, and a key that isn't listed gets 0.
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
  If the buying power can't be read, it doesn't send.
- **While an XSP entry isn't finished,** range-edge waits, for the same reason.
- **These checks run before every order that starts anew:** the first one, and any order sent when none of range-edge's was
  working, for example after a refusal, a wait for a price or a restart. The account check then leaves out range-edge's own
  orders and fills. **A replacement sent directly after its cancel is confirmed** repeats Pause and Emergency stop and, while main's
  entry isn't finished, the money check, for the remaining spreads only. Without the money, range-edge waits with no order out. The strikes stay fixed from the first order on.
- It reads its orders half as often as main, and slows down after any "too many requests" reply in the app.
- **A limit for both together** can be saved on the dashboard. Range-edge gets what main's size leaves of it. It never
  reduces main. With none saved, main's own cap is used, so range-edge gets nothing on a day when main uses its whole
  cap. The card says so.

### 4. Emergency stop

- It closes both, contract by contract, short legs first, and only what the app opened.
- Today it sells delivered shares and books prices only for main's key. That is fixed for every QQQ strategy before
  range-edge can be switched on.
- Switching one off stops its new entries. An open spread is still managed and held to expiry.
- **Delivered shares follow the contract.** At most one of the two can end between its strikes. Both can still deliver
  shares on one day, for example if Alpaca buys back only the short leg of each. Each delivery names its contract, so
  each lot is booked to its owner. The app refuses, and alerts, only if the totals don't match the account or the two
  lots have opposite directions.

### 5. A record of real prices, without orders

A small read-only task records range-edge's strikes and quotes each trading day, **while the strategy is off.** The
user sees real prices before deciding.

- It has no order code and makes no request to Alpaca. A test checks both.
- It touches the quote stream only after main's entry has finished, or main's day is over, and asks for no candles. On a
  day when main is still filling at 10:31, there is no price to compare.
- It compares the credit it could have taken with the price the backtest uses. **2 cents or less on average is good;
  more than 3 is a reason not to switch it on.** This needs at least 10 trading days. They can show the price, not
  whether the strategy makes money.

## Phases

After the Emergency stop fixes, the first two QQQ fixes and the price feed fix. **Phases 1 to 4 go live in one release,**
with the strategy off and its switch refusing. Each is its own reviewed pull request; the full suite and the rehearsal run
on the exact release. After one clean day that is booked right, phase 5 follows. The settings protection comes after it.

| # | What | Who | Trading path? |
| --- | --- | --- | --- |
| 1 | The strike rule as a pure function, and the price record | XSP strategy; the rule checked by Strategy section | No |
| 2a | Caps, shares and names work for a list of QQQ strategies; only main exists and trades | XSP strategy | **Yes** |
| 2b | Emergency stop, booking and recovery work for the same list | XSP strategy, reviewed by BACKEND | **Yes** |
| 3a | The entry rules as pure functions, and the rollback check | Strategy section | No |
| 3b | The strategy itself, switched off, with the switch refusing | QQQ LIVE | **Yes** |
| 4 | The card, the limit for both, Journal, Calendar and chart | FRONTEND | No |
| 5 | The proof: both strategies on recorded days. Then the "not ready" refusal is removed | QQQ LIVE | **Yes** |

Phase 2 is the part that touches today's spread. Its proof runs on its own and again on the exact release: every recorded
day identical, and the live caps, shares and sizes unchanged.

After phase 5 it is finished and switched off.

**Rollback.** Two kinds of older version matter. From phase 2b on, booking, Emergency stop and the position count read
range-edge's saved days, even while the app has no such strategy. A version before 2b doesn't know them.

Going back is refused in these cases:

- **To any version without the strategy:** range-edge holds a spread or shares, or has a day that isn't booked, because
  nothing would manage it. Or it is switched on, because the saved "on" would start it again at the next upgrade. The user
  switches it off first.
- **To a version before 2b:** range-edge has **ever** had shares delivered, even on a day long since booked. That version
  would count their sale but not their delivery. Its QQQ share count would be wrong for good, and its Emergency stop could
  leave main's shares unsold.

**Allowed with a warning: to a version before 2b, when range-edge has days that expired without shares.** That version
counts their contracts as still open, for good. It reports a mismatch at every start, and its Emergency stop still closes
today's positions but **never reports flat**. The warning names the days and says to check Alpaca after every Emergency stop.

**Allowed, whatever range-edge holds: to a version that manages it,** which is phase 5 or later. The first version in the app
and phase 3b have the strategy but refuse to switch it on, so they count as versions without it.

SYSTEM MAINTAINENCE enforces this before every rollback, with a small read-only command from phase 3a. It is given the
target version, reads from the code there what it can do, and answers "allowed", "allowed with a warning" or "refused" and
why. It reads the database, not the app, because a broken version may not answer. If it can't read the database, that is a
refusal, except when the target manages range-edge: then nothing in the database could change the answer.

## Consequences

- The two mostly lose on the same days, so range-edge adds risk rather than spreading it.
- Shares that the account can't carry can make Alpaca lock QQQ options for a time. That would stop both.
- A fault in the shared QQQ code reaches both. The recorded days are the protection.
- How Alpaca pairs two open spreads when it closes early isn't published. Booking goes by contract, so it doesn't
  depend on the pairing.

## Where in the code

`strategies/qqq_credit_spread/` (one runner, two instances), `broker/ledger.py`, `engine/kill_*.py`,
`engine/recovery.py`, `broker/account_mode.py`, `services/strategy_caps.py`, `services/fund_allocation.py`.
