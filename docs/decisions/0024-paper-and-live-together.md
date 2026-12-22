# ADR-0024: Several trading accounts (paper and live) in one service and one dashboard

Status: **Superseded** (2026-12-22, never built). The user: "lets switch to live account
only, i do not need paper account". The app stays single-process, single-account, in live
mode as #175 built it. This draft is kept for the record only; nothing here is planned.
The dashboard-editable live caps (section 4) carry over to the single live account.

- one background service trading the paper and the live account at the same time, shown
  in one dashboard;
- **any number of accounts** (for example a second live account later);
- "i do not need switch": **no UI control that starts or enables an account**;
- the screens in section 8.

Builds on #175 (live mode) and ADR-0023 (the login).

## Context

Today (`main` f17b6e7, #175 and #174) each backend process trades **one** Alpaca account:

- the account is chosen by `ALPACA_ACCOUNT_MODE` in the process's environment;
- it has its own database (`trading.db` for paper, `trading-live.db` for live) and its own
  keys;
- it has a startup check and a trader lock;
- the database stamp (`app_meta`) records the mode and, for live, the Alpaca account
  number. A database can't be opened by another mode or by keys that reach another
  account.

CODE REVIEWER's round 4 on #175 pinned "one Alpaca account per process and per database".
The code is single-account throughout. Each of these reads one account's settings:

- the Alpaca client;
- the ledger and the order paths;
- the `trade_updates` listener;
- the fee reconciler and the QQQ expiry booking;
- the kill-switch task registry;
- every strategy's store.

## Decision (proposed)

### 1. One process per account, from an account registry (recommended)

Each Alpaca account gets **its own backend process**, listed in one **account registry**.
All of them run under one service: one supervisor, started by one LaunchAgent.

The registry is a Mac-side file, `backend/accounts.toml`. SYSTEM MAINTAINENCE edits it on
the user's OK; the app never writes it, and the UI can't change it. One entry per account:

| Field | Example | Notes |
| --- | --- | --- |
| `id` | `paper`, `live`, `live2` | Short, stable; used in URLs and alert prefixes |
| `label` | "Paper", "Live (main)" | Shown in the UI |
| `kind` | `paper` / `live` | Becomes that process's `ALPACA_ACCOUNT_MODE` |
| `port` | 8001, 8002, … | 127.0.0.1 only, except the front door (below) |
| `database` | `trading.db`, `trading-live.db`, `trading-live2.db` | One file per account, never shared |
| `keys_file` | `backend/.env.live2` | Created by the user only; never read by a Claude session or written by the app |
| `settings_file` | `backend/settings-live2.env` | That account's strategy parameters and caps (section 4) |
| `max_cap` | 5 | The highest cap the UI may set on this account (section 4) |
| `enabled` | true / false | false = the supervisor doesn't start it |

- **Adding or removing an account** is a Mac-side change, like the mode and the keys today:
  - the user creates the keys file;
  - SYSTEM MAINTAINENCE adds the entry and starts the process, after hours, on the user's
    OK.
- **Each process keeps everything it has today, with no shared trading state:**
  - its executors, keys, ledger and reconciler;
  - fee and expiry booking, and the `trade_updates` listener;
  - the kill registry, and the trader lock (per database file);
  - #175's startup check, including the account-number pin in the database stamp.
- Alpaca's rate limit is per account, so each process has its own budget.
- **Never two processes on one Alpaca account.** The front door compares each process's
  (masked) account number at startup and refuses to route to a duplicate, with an alert.
  The database pin already stops one database being used by two different accounts.

**The front door.** One process is marked `front_door = true` in the registry: the first
paper account. It is the only one listening on the LAN, and it:

- serves the UI and handles the login (ADR-0023);
- serves `GET /api/accounts`: the registry's ids, labels and kinds, each with running /
  not running and its startup-check result;
- proxies `/acct/{id}/api/...` and `/acct/{id}/ws` to that account's process, with an
  internal token (handled like ADR-0023's other tokens). Paths, bodies and WebSocket close
  codes (4401/4403) pass through unchanged. Its own account stays on `/api` and `/ws`, as
  today, and `/acct/{front_door_id}/api` and `/ws` alias them, so the UI's
  `api.account(id)` has one code path for every account, the front door included.

The other processes accept only the internal token, plus their own monitor token.

**The front door's answers on `/acct/{id}/...`** (pinned for FRONTEND, so the UI never has to
guess):

| Case | Answer |
| --- | --- |
| No login session | 401, the same as `/api` (the UI shows the login screen) |
| Unknown `id` | 404 `{detail: "unknown account"}` |
| Account `enabled = false`, or its process unreachable | 503 `{detail: "account not running", account: id}` on every path, `system/status` included, so one call tells the UI to show "not running" |
| Process running but its startup check failed | Passed through. The process runs as an observer: reads work (positions stay visible), `system/status` shows the check and its reason, and trading calls answer 409 with the reason |
| Anything else | Passed through unchanged |

**Sockets:** in phase 3 the UI keeps one WebSocket, to the front door (its own account's
`/ws` and market data). It reads every other account by REST polling: account, positions and
system status every 5–30 s. So `/acct/{id}/ws` isn't needed in phase 3. If it is added
later, the proxy passes the 4401/4403 close codes through. Polling is one set of requests
per account. Beyond about 5 accounts, a batched `/api/accounts/summary` on the front door
would replace it; phase 3 doesn't need it.

**Rejected: one process with an account dimension.** Every one of the account-bound
modules in the Context above would need an account parameter. That is the highest-risk
kind of change: one missed parameter sends a real order to the wrong account. It is also
weeks of work. N accounts make this risk larger, not smaller, because two live accounts can
be mixed up with each other, not only with paper. One process per account keeps the
isolation for free, and #175's checks already enforce it.

The cost of one process per account:

- about 80 MB of memory per account;
- one more process to restart per account.

For the 2–4 accounts the user expects, that is acceptable (see Risks).

### 2. Data

One database per account. **No account column** in a shared database. The separation is
what stops one account's rows from reaching another account's decisions.

### 3. The dashboard

- Every screen shows each running account **side by side**, clearly labelled:
  - paper accounts in grey;
  - live accounts in red, marked "real money";
  - live accounts first.
- **No combined P&L across accounts** anywhere; every total is per account.
- The UI calls each account through the front door and draws each account on its own. One
  account being down never hides the others; its card says "not running" or "check
  failed".

### 4. Strategies, settings and caps (per account)

- Each strategy runs **one worker per account it is on**.
- Each account has its own strategy parameters, allocation, caps and choice of which
  strategies run. Accounts don't have to agree, so there is no mismatch alert.
- **Storage, per account:**
  - Strategy parameters (`XSP_FLY_*`, `QQQ_SPREAD_*`) and the caps go in that account's
    `settings_file`. The first paper account keeps reading `backend/.env`, as today.
  - Allocation, which strategies run (activation, Pause/Stop) and halts are already in each
    process's database, so they are per account by construction.
  - ADR-0008 extends naturally: **each process is the only writer of its own settings file
    and its own database.**
- **The caps** (the most flies / spreads per day: `XSP_FLY_MAX_FLIES`,
  `QQQ_SPREAD_MAX_SPREADS`) **are editable from the dashboard, for live accounts too** (the
  user, 2026-12-22). This replaces the earlier "Mac-only caps". The guards:
  1. **The login.** The monitor and refresher tokens can't do it; they are GET-only.
  2. **A "real money" confirmation** for any change on a live account, naming the account,
     the strategy and the old and new value ("Live (main): XSP fly cap 1 → 2 per day, real
     money?").
  3. **Validated by the account's process:**
     - a whole number from 0 to the account's `max_cap` (registry, set on the Mac;
       proposed default 5). 0 means the strategy can't open on that account;
     - only while the account's process is running and its startup check has passed;
     - a cap change applies to the **next entry**. It never resizes or adds to an open
       position.
  4. **Applied without a restart.** A saved cap is re-read in-process by that account's
     next entry decision. No restart, which is never allowed in market hours.
  5. **Paper vs live.** Paper keeps today's "unset = no cap". `max_cap` and the cap-0
     activation refusal apply to live accounts only.
  6. **Audited.** Every change (any account) writes a row to a new `settings_audit` table in
     that account's database: when, the login session (id only), the setting, the old and
     new value, and the client IP. On a live account it also sends an alert, "[LIVE main]
     XSP fly cap changed 1 → 2". The audit is read-only in the UI (a "History" list in
     settings).
- **This reverses #175's rule** that the caps come from the process environment only
  (`config.py`, reviewed by CODE REVIEWER on that basis). It reverses it for the caps only:
  the mode and the keys stay environment-only.
- **Still Mac-only, never UI-editable:**
  - the account registry, mode and keys (#175);
  - the per-account ceiling `max_cap`;
  - for live accounts, order routing (`ENABLE_LIVE_ORDERS`). Paper keeps today's API-tab
    control.
- **Shared between accounts:** nothing that trades. Display preferences only (theme,
  layout).
- **Background jobs:**
  - Data-only jobs run once, in the front door: the one-minute market archive and the
    daily backtest refresher.
  - Account jobs run in each process: the fee reconciler, the QQQ expiry booking, the
    `trade_updates` listener, and startup recovery.

### 5. Market data (Tastytrade)

**The user's rule:** if Tastytrade doesn't allow a second session, the other accounts use
the front door's quotes. They read quotes, chains and bars from it over the internal token,
the same way the XSP refresher reads bars today. The user-approved read-only probe (a
second concurrent session, after hours, quotes only, no orders, run once by BACKEND)
decides it.

**My recommendation, for the user to decide (see "Open for the user"):** with N accounts,
use **one Tastytrade session for all accounts, in the front door, even if the probe
succeeds**. N sessions on one login is not something to rely on, and one session is one
connection to watch.
- **The cost:** with the front door down, the other accounts can't price new entries and
  lose their own quote checks. Open positions stay protected:
  - XSP's resting broker stop-limits at Alpaca;
  - QQQ's hold to expiry.

  An alert fires.

### 6. The kill switch

- **Per account:** one Kill button per account card, sent to that account's process. One
  account's kill can never touch another account, because they are different processes
  with different keys.
- **"Kill all"** sends to every running account and reports each result separately.

### 7. Turning an account on and off (no UI switch)

- **An account is enabled on the Mac, never from the UI** (#175's rule, unchanged):
  - SYSTEM MAINTAINENCE, on the user's OK and outside market hours, sets `enabled = true`
    and starts its process.
  - Turning an account off is the reverse, once that account is flat (or after its Kill).
- The dashboard only **shows** whether each account's process is running, its startup
  check and its trader state. No token can start, stop or enable an account.
- This is about the account **process**. Turning a single strategy on or off for an
  account, while that account runs, is a UI switch with guards (section 8).

### 8. The screens (the user, 2026-12-22)

The user asked for:

- one Strategies section, with each strategy's detail and performance, an **on/off button**
  and **which account(s) to trade it on, more than one allowed**;
- every account on **Home**;
- a new **Positions** section below Home;
- **Allocation** for every account.

**The account selector needs no new model.** "Strategy S trades on account A" is exactly
"S is activated in A's process". Each database already stores that
(`strategy_state.status`), and `_resume_active_workers` picks it back up after a restart.

- **One on/off chip per account, per strategy.** For example "Paper ● Running", "Live
  (main) ○ Paused". Several can be on at once, with one worker per account, each with its
  own settings, sizing, ledger and P&L.
- **On** = `POST /acct/{id}/api/strategies/{key}/activate`.
- **Off** = the existing `/{key}/stop`, which is **Pause**: no new entries, and an open
  position is managed to its normal close (for QQQ, held to expiry per ADR-0022). Off
  never flattens; Kill does.
- No "assigned strategies" list and no account column are added: each account's
  activation state *is* the assignment.

**Turning a strategy on for a live account (real money)** is allowed, with guards that the
account's process enforces itself (the UI guards are a convenience, not the check):

1. the login;
2. a **"real money" confirmation** naming the account, the strategy and its cap ("Start XSP
   iron fly on Live (main), real money, at most 1 fly a day?"). Turning off needs no
   confirmation;
3. only while that account's process is running and its startup check passed; otherwise
   the chip is disabled and nothing is queued;
4. only with a cap of at least 1 on that account. With 0 or no cap, the process refuses
   (409, "no cap set") and the UI points to the cap setting. The UI's signal, before
   asking: that account's `/acct/{id}/api/strategies` shows `sizing.rule.max_units` null or
   0 for the strategy on a live account. It disables the chip with "No cap set", linking to
   the strategy's settings.

**The #174 fail-safe, per account:** an account whose kind isn't known keeps the real-money
confirmations on. Only an account whose own `system/status` explicitly says mode `paper` is
drawn as paper.

**The four screens.** Market data (`/ws/market`, quotes, the overview) comes from the front
door only.

| Screen | What it shows | Source, per account |
| --- | --- | --- |
| **Home** | One card per account, live first: equity, cash, buying power, day P&L, **MTD and YTD**, trader state, running / not running and its startup check. An account that isn't running collapses to one line ("not running, started on the Mac only") | `/acct/{id}/api/account`, `/api/system/status`; MTD/YTD below |
| **Positions** (new, below Home) | A summary line of strategies running per account ("Paper 2 running · Live (main) 1 running"). Then grouped by account, then strategy: each strategy row shows running/paused and **today's P&L**, and expands to its legs (contract, side, qty, entry, mark or exit, P&L). Each account header shows that account's **today, MTD and YTD totals**. MTD/YTD are per account only, never per position | `/acct/{id}/api/strategies/live-positions`, `/api/positions` |
| **Strategies** | One panel per strategy, with an on/off chip per account. The detail view has settings (including the caps), risk and performance, with a tab per account. Backtests are account-free and shown once | `/acct/{id}/api/strategies`, `/{key}`, `/{key}/performance`, `/{key}/risk` |
| **Allocation** | Every account in one view, one column per account: each strategy's percent of **that** account's equity, and the dollar amount. Each column sums to at most 100% on its own. A save on a live account needs "real money" | `GET/PUT /acct/{id}/api/allocation` |

**MTD and YTD, per account** (the user: per account only):

- Each process sums its own booked P&L across its strategies, from its own `trades` and
  strategy session tables. The per-strategy logic already exists in `strategy_summary.py`
  (`month_to_date`, `year_to_date`, ET session dates); phase 3a adds the account-level sum
  on `/api/account/summary`.
- This is the app's **strategy P&L**, labelled as such. It is not Alpaca's equity change,
  which also moves with deposits and anything traded outside the app.
- A new account starts from its fresh database, so its YTD starts at its first trade; the
  card says "since <first day>".
- Open positions add their unrealised P&L to "today" only, never to MTD/YTD until booked.
- Nothing is summed across accounts.

**The frontend build** (FRONTEND's review, 2026-12-22):

- an account-scoped client, `api.account(id)`, with per-account caches and sockets. It
  defaults to the front-door account, so today's screens don't change;
- an `account` prop on the existing components (StrategyPanel/Card, RiskCard,
  PeriodFigures, StrategyLegs/LiveStrategyPositions, AllocationTab, CalendarTab,
  KillSwitch);
- account headers in place of the single mode badge, and one status pill per account in
  the toolbar.

The user wants FRONTEND's clickable mock-up of Home, Positions and Strategies before any
of this is built.

## Phased plan

| Phase | What | Who | Effort (rough) |
| --- | --- | --- | --- |
| 0 | The login (ADR-0023) | BACKEND | in progress |
| 1 | FRONTEND's clickable mock-up of Home, Positions, Strategies (N accounts, cap editing); the user reviews it | FRONTEND | ~½ day |
| 1b | The Tastytrade second-session probe (user-approved, run once by hand) | BACKEND | hours |
| 2 | The account registry and supervisor; one process per account on 127.0.0.1; the front door's `/api/accounts`, the `/acct/{id}` proxy and the internal token; the duplicate-account check; per-account settings files; quotes from the front door; SYSTEM MAINTAINENCE's restart and checks for every account | BACKEND, SYSTEM MAINTAINENCE | 4–5 days |
| 3a | Caps in the per-account settings file, editable through the settings API: validation (0..`max_cap`, account running, next entry only), the `settings_audit` table and the live alert; the cap-0 activation refusal; `/api/account/summary` (account today/MTD/YTD, strategies running); tests | BACKEND | 2 days |
| 3b | The account-scoped client and hooks for N accounts (REST polling for non-front-door accounts: staggered, paused for not-running accounts, backing off on 503); Home (one card per account, live first), the Positions section, the toolbar pills | FRONTEND | ~3½ days |
| 3c | Strategies (a chip per account with the real-money confirm, the detail view's account tabs), Allocation (a column per account), Kill per account and Kill all, the not-running and check-failed states | FRONTEND | ~3–4 days |
| 3d | Cap editing in each account's strategy settings: the real-money confirm with the old and new value, 0..`max_cap` validation, the History list, the 409 link, tests per account kind | FRONTEND | ~1 day |

- 3b–3d can start against the front-door account alone, previewed with a database copy per
  process, before phase 2 lands.
- Each phase is its own PR with review.
- Real money stays off (no live process is started) until phases 2 and 3 are reviewed and
  the user gives SYSTEM MAINTAINENCE the OK to start a live account.
- Total: about 14–16 working days after the login, plus review (FRONTEND's figures: ~7½–8½ days).

## Risks

- **Real money from the UI.** Two controls can now move real money: a strategy's chip on a
  live account, and a live cap. Both are guarded by the login, a confirmation, and checks
  that the account's own process enforces (running, startup check, the `max_cap` ceiling).
  Both are audited, and a live change alerts. A stolen login session could raise a cap up
  to `max_cap`, but never past it, and never change the registry, mode or keys.
- **Two accounts on one Alpaca account, or a mix-up between two live accounts.** The
  database pin, the front door's duplicate-account check, distinct labels and colours, and
  account-prefixed alerts ([LIVE main] / [LIVE live2] / [PAPER]).
- **Mac resources.** About 80 MB of memory per account; PaperNest keeps priority. SYSTEM
  MAINTAINENCE measures and reports before each account is added.
- **The front door is a single point of access, and the only quote source.** If it is down:
  - the dashboard is down;
  - the other accounts can't open new trades, but keep managing open ones;
  - Kill for those accounts goes through SYSTEM MAINTAINENCE's runbook.
- **N processes to restart and keep in step.** The same `main` for all, restarted together
  after hours by the supervisor.
- **Tastytrade sessions.** The probe decides whether a second session is allowed (section
  5); the recommended single session avoids depending on it.

## The user's answers (2026-12-22, via the PM)

1. **Layout:** each account side by side with its own P&L; no combined total.
2. **Settings:** each account has its own strategy settings; no mismatch alert (section 4).
3. **Tastytrade:** if two sessions aren't allowed, the other accounts use the front door's
   quotes (section 5).
4. **The probe:** approved: one short, read-only second-session test after hours, quotes
   only, no orders.
5. **No UI switch for an account** (section 7).
6. **Screens** (section 8): Strategies with on/off and multi-account selection, every
   account on Home, a Positions section, Allocation for every account.
7. **Any number of accounts** (section 1).
8. **MTD/YTD per account only**; positions show today's P&L (section 8).
9. **Caps editable from the dashboard** behind the login, a "real money" confirm,
   server-side validation and an audit (section 4). The mode and keys stay Mac-only.

## Open for the user (via the PM)

- The per-account cap ceiling `max_cap`, set on the Mac (proposed: 5 a day). Or no ceiling,
  only the confirmation?
- Should a cap *decrease*, which reduces risk, also need the "real money" confirmation?
  Proposed: yes, for every live change, to keep one rule.
- **One Tastytrade session for all accounts** (section 5), even if the probe allows more?
  The cost: every account depends on the front door to open new trades.
