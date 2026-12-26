# ADR-0031: IBKR as a second broker, one broker a day

Status: **Approved to build** by the user (2026-12-26, via the PM: "just build IBKR design"), in the phases
below; not built. · Code read at `main` 7249d1c.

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
  and matching the app's own; and equity of at least $2,000 plus the largest loss the day's trades can bring.
- The user chose to skip a day rather than trade late. This is an exception to ADR-0027.
- Fees and expiry results that arrive late are still read from the broker of that day.

### 2. Which strategy

- **XSP first, one contract.** It settles in cash, so no shares are ever delivered.
- **QQQ stays blocked on IBKR** until its expiry booking is proved and IBKR is shown to accept a spread held to
  expiry. It can end with 100 shares per contract, which a small account can't carry.
- **So on an IBKR day, QQQ doesn't trade at all** until then.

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
  Phase 5's test script is the one exception. It connects only to the paper login, and stops if the
  account isn't a paper one.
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
- **Expiry:** XSP is booked at the settlement value the same day, as provisional, as today. IBKR's own record
  must then confirm it. IBKR's Flex report is the likely source; its pages don't say how the API reports it.
- **Fees:** real commissions, reported with each fill, in the Journal, in sizing and on the Backtests tab.

### 7. What the app stores

The port, the client number, the account id and the Flex report token. The user enters the last two in
`.env.live`. The host is always this Mac. The app never sees the username or password.

## Phases

- **The safety queue comes first:** startup retry, Kill fixes, released version, guard, routing removal.
- Each phase is its own PR or set of PRs, and ends with a go/no-go. **A no-go stops the work** and goes to the
  user.
- **Nothing that can send an IBKR order is merged without the user's OK for that exact step,** the paper login
  included.

**Can't send an IBKR order:**

| # | What | Who | Size | Go only if |
| --- | --- | --- | --- | --- |
| 0 | Record today's Alpaca requests, as tests. IBKR's fees on the Backtests tab. Try the Python library in a separate environment | QQQ LIVE, XSP, FRONTEND, SYSTEM MAINTAINENCE | Small | Recordings repeat exactly; the library runs on Python 3.14 |
| 1 | The boundary, with only Alpaca behind it | BACKEND, QQQ LIVE, XSP | Large | Every recorded request is identical, then one full live day passes |
| 2 | Gateway connection and status, read only, with no order code | BACKEND | Medium | Ready by 09:15 on 10 trading days in a row, two weekly logins included |
| 3 | Replay and booking: saved fills, lost replies, IBKR's own closing, reading IBKR's report | BACKEND, XSP | Large | Every recorded case books correctly |
| 4 | The switch, the broker of the day, the Journal label. IBKR can't be chosen yet | BACKEND, FRONTEND | Medium | With Alpaca chosen, nothing changes |

**Can send an IBKR order. The user's OK for each:**

| # | What | Who | Size | Go only if |
| --- | --- | --- | --- | --- |
| 5 | A test on IBKR's paper login, by a separate script that refuses any live account | BACKEND | Small | IBKR accepts the trade, and **IBKR's own record of one real expiry is read correctly** |
| 6 | Orders, Kill and the guard | BACKEND, XSP | Large | Credit sign, lost reply, partial fill, disconnect and Kill all pass |
| 7 | One XSP contract live, the user watching | All | – | The result is booked and confirmed before a second trade |
| 8 | QQQ, only on a new decision | QQQ LIVE | Large | Section 2 |

**The earliest proof of the expiry result is phase 5.** If the paper login can't give one, we stop there and ask
the user. Phase 3 can show only that a report is read correctly, not that IBKR sends what we need.

**Rollback:** choose Alpaca, which applies on the next trading day. During the day, On/Off and Kill. Until phase
6 is live, IBKR can't be chosen.

## Unknown until tested

- How IBKR's API reports expiry, and when the report is ready.
- Whether XSP's broker-side stops (ADR-0006) keep working at IBKR while Gateway is down. XSP's own stops need
  the connection, so this decides how safe a disconnect is.
- What happens to a working order when Gateway disconnects.
- The price step for combinations, and whether each leg gets its own fill report.
- Whether the API can show IBKR Pro or permission to trade spreads. Until it can, the user confirms both once.

## What this changes

- **ADR-0027:** a day is skipped if IBKR isn't ready.
- **ADR-0029:** a second broker, with the stricter rule in section 5.
- **ADR-0012 and ADR-0022** apply to Alpaca days. IBKR has its own fees and expiry evidence.
