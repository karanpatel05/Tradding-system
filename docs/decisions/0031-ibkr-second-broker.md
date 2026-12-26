# ADR-0031: IBKR as a second broker, one broker a day

Status: **Approved to build** by the user (2026-12-26, via the PM: "just build IBKR design"). Phase 1
may start; the rest waits as described below. Not built. · Code read at `main` 7249d1c.

**The biggest risk comes first.** IBKR's documents don't say how it reports the way a spread ended at expiry, and
the app needs that every day. So before any large work, a small script outside the app opens one spread on
IBKR's paper login, lets it expire and records exactly what IBKR reports (phase 4). **If that can't be proved, the
work stops there.** Until it is, IBKR trades nothing.

## Context

The app sends every order to Alpaca. The user wants not to depend on one broker.

The app traded through Interactive Brokers (IBKR) until July 2026, using IB Gateway, a program that runs on
the same Mac. It was removed because Gateway dropped the connection daily and IBKR's option prices were
unreliable. Its nightly restart and the app's reconnecting were already automatic then. So **Gateway will be
the weak point again,** and some days will probably be missed. Prices now come from Tastytrade, so only the
order side is affected.

What IBKR's own pages say:

- **At least $2,000 net equity** is needed to
  [open a credit spread or butterfly](https://www.interactivebrokers.com/support/faq/content/uncovered-option-position-113945273),
  in a cash or a margin account.
- **The $1.00 order minimum applies to each leg**
  ([pricing](https://www.interactivebrokers.com/en/pricing/commissions-options.php)). Holding to expiry adds
  no commission.
- **On expiry day IBKR may close positions itself,**
  [generally from two hours before the close](https://www.interactivebrokers.com/support/faq/content/expiration-corporate-action-related-liquidations-1163245142),
  if the account couldn't carry the settlement. Another page says two and a half.
- **The API needs an IBKR Pro account,** and Gateway needs a login by hand every week.

## Decision

### 1. One broker a day

- The broker is chosen in Connections, for the whole app. **Alpaca is the default.**
- A change takes effect at **09:15 ET on the next trading day** and can be cancelled until then. The app then
  saves that day's broker, and nothing changes it during the day, a restart included. A day with no saved
  broker is Alpaca.
- **From 09:15 to 09:25 the app checks both sides:**

| Result | That day |
| --- | --- |
| The old broker is clear and the new one is ready | The switch happens |
| The old broker still holds a position, an order, shares or an unbooked day | No switch and no new trades, with an alert. The old broker keeps managing it. Tried again next trading day |
| IBKR isn't ready | No new trades, with an alert. **Never a silent return to Alpaca** |

- **"Ready"** is checked every morning on IBKR: connected; the intended live account; orders and fills readable
  and matching the app's own; and enough equity. For one contract that is at least **$2,250 for QQQ** or
  **$3,250 for XSP**: IBKR's $2,000 plus the largest loss of the day, rounded up. More contracts add their own
  largest loss.
- The user chose to skip a day rather than trade late. This is an exception to ADR-0027.
- Fees and expiry results that arrive late are still read from the broker of that day.

### 2. Which strategy

- **QQQ first, one contract,** and only if phase 4 shows that IBKR accepts a spread held to expiry and that the
  app can read how it ended. QQQ can end with 100 shares per contract, which a small account can't carry. So
  IBKR may refuse the order or close the spread early.
- **What the user is told:** "Held to expiry unless IBKR closes it first."
- **At IBKR, QQQ needs a credit of at least $0.10.** Today's minimum of $0.02 couldn't pay IBKR's fees.
- **XSP stays blocked on IBKR** until it has passed its own checks. It settles in cash but needs more money, and
  its stops need the connection. On an IBKR day, a blocked strategy doesn't trade.

### 3. The boundary

Each broker gets its own version of the app's order functions: send, find, read and cancel; positions and open
orders; Kill; the account check; the broker's own closing; expiry evidence; and fees. IBKR returns orders in
the shape the strategies already read. It doesn't imitate Alpaca's web service, because that would hide real
differences.

**Alpaca's behaviour must not change.** Every request the app sends to Alpaca over a set of recorded days must
be identical before and after.

### 4. Orders at IBKR

- **After a lost reply, never resend.** Alpaca refuses a repeated id. At IBKR a repeated order number can
  [change the open order](https://www.interactivebrokers.com/docs/tws-api/doc/orders/modify-order). The app
  saves its reference first, then looks for it in open orders, completed orders and fills. If it still can't
  tell, it holds and alerts.
- **The app saves its own fills,** because Gateway
  [returns them only since midnight](https://www.interactivebrokers.com/docs/tws-api/doc/order-management/execution-details).
  A record closes only when the saved fills prove the leg gone.
- **Kill cancels the app's own orders one by one,** never with IBKR's "cancel all", which would also cancel the
  user's own.
- **Gateway's "Maintain and resubmit orders" must be off.** It is
  [on by default](https://www.interactivebrokers.com/docs/tws-api/doc/tws-settings/intelligent-order-resubmission)
  and could send an old order after a reconnect.
- **IBKR's order preview isn't proof that an order is safe.** IBKR
  [lists an error](https://www.interactivebrokers.com/docs/tws-api/doc/error/codes) saying it isn't supported
  for smart-routed combinations.

### 5. The guard

Once the user has logged in, any program on the Mac can reach Gateway without a key. So this is stricter than
ADR-0029:

- **To connect at all:** only the live service, holding the trader lock.
  Two scripts outside the app are the only exceptions: phase 3's check, which has no order code, and phase
  4's test. The test stops unless **IBKR itself reports a paper account;** a setting isn't enough. It never opens
  the app's databases.
- **To send an order:** also a passed IBKR account check, on a day whose broker is IBKR.
- The broker that isn't in use refuses every order.
- Tests may never open a connection, this Mac included.

**If Gateway is down when the app starts,** the app starts anyway, says so, alerts and blocks new trades. It
doesn't wait as it does for Alpaca, because Gateway may need a person.

**Kill can't work while Gateway is down.** It says "couldn't reach IBKR; positions may still be open" and never
shows flat. The user closes in IBKR's own app, with a second username, because one username can only be logged
in once.

### 6. Booking

- **IBKR's own closing:** the app watches for it from two and a half hours before the close. It books IBKR's
  real price and commission and alerts at once.
- **Expiry:** the day is marked provisional, as today, until IBKR's own record confirms it. The result is never
  guessed. IBKR's Flex report is the likely source; its pages don't say how the API reports an expiry.
- **Fees:** real commissions, reported with each fill, in the Journal, in sizing and on the Backtests tab.

### 7. What the app stores

The port, the client number, the account id and the Flex report token. The user enters the last two in
`.env.live`. The host is always this Mac. The app never sees the username or password.

## Phases

**Phases 1 to 4 don't touch the app's trading code.** They answer the cheap questions first. Only phase 1 starts
now.

| # | What | Who | Size | Done when |
| --- | --- | --- | --- | --- |
| 1a | Tests that record every request the app sends to Alpaca on a set of made-up days | QQQ LIVE, XSP | Small | The recordings repeat exactly |
| 1b | IBKR's fees on the Backtests tab, for QQQ and XSP, lowest and highest case, labelled "backtest, estimated IBKR fees" | Strategy section, FRONTEND | Small | The user has seen the cost in the app |
| 1c | A trial of the IBKR Python library in a throwaway environment | SYSTEM MAINTAINENCE | Small | It is known whether it runs on Python 3.14 |
| 2 | An IBKR Pro account with spread permission, a second username, and Gateway on this Mac | User | – | The user can log in |
| 3 | A read-only check of Gateway every trading morning, by a script outside the app | SYSTEM MAINTAINENCE | Small | **Gate A** |
| 4 | One QQQ spread held to expiry on IBKR's paper login, by a script outside the app that refuses a live account | QQQ LIVE | Small | **Gate B** |

**The gate before phase 5. All four are needed:**

- **Gate A:** Gateway is ready by 09:15 ET on **10 trading days in a row**, two weekly logins included.
- **Gate B:** IBKR **accepts the trade** at the planned balance, and **its own record of the expiry is read
  correctly** for all three endings: worthless, full loss, and between the strikes. If the paper login's record
  can't stand in for a live one, that is a no.
- The safety queue is live: startup retry, Kill fixes, released version, guard, routing removal.
- The user has seen the results of phases 1 to 4 and says go.

Phase 4 can run as soon as the user has a paper login. It doesn't wait for phase 3 or the safety queue.

**If gate A or gate B fails, the work stops** and the user is told.

| # | What | Who | Size | Go on only if |
| --- | --- | --- | --- | --- |
| 5 | The boundary, with only Alpaca behind it | BACKEND, QQQ LIVE, XSP | Large | Every request recorded in 1a is identical, then one full live day passes |
| 6 | The switch, the broker of the day, the Journal label, real fees. IBKR can't be chosen yet | BACKEND, FRONTEND | Medium | With Alpaca chosen, nothing changes |
| 7 | Orders, saved fills, Kill and the guard | BACKEND | Large | Credit sign, lost reply, partial fill, disconnect and Kill all pass |
| 8 | QQQ's expiry booking and IBKR's own closing | QQQ LIVE | Large | Every recorded case books correctly |
| 9 | One QQQ contract live, the user watching | All | – | The result is booked and confirmed before a second trade |

- **Nothing that can send an IBKR order is merged without the user's OK for that exact step.** That covers
  phases 4, 7 and 9, the paper login included.
- **Rollback:** choose Alpaca, which applies on the next trading day. During the day, On/Off and Kill. Until
  phase 9, IBKR can't be chosen.

## Unknown until tested

- How IBKR's API reports expiry, when the report is ready, and whether the paper login gives one.
- How often IBKR would refuse or close our QQQ spread early. One paper trade can't answer this.
- Whether XSP's broker-side stops (ADR-0006) keep working at IBKR while Gateway is down. XSP's own stops need
  the connection, so this decides how safe a disconnect is.
- What happens to a working order when Gateway disconnects.
- The price step for combinations, and whether each leg gets its own fill report.
- Whether the API can show IBKR Pro or permission to trade spreads. Until it can, the user confirms both once.

## What this changes

- **ADR-0027:** a day is skipped if IBKR isn't ready.
- **ADR-0029:** a second broker, with the stricter rule in section 5.
- **ADR-0012 and ADR-0022** apply to Alpaca days. IBKR has its own fees and expiry evidence.
