# ADR-0024: Paper and live trading together, in one service and one dashboard

Status: **Proposed** (design only; nothing built). · Date: 2026-12-22 · Source: the user's
requirement, relayed by the PM: one background service running the paper and the live
account at the same time, shown in one dashboard. The user then corrected: **"i do not need
switch"**, so there is **no LIVE on/off switch in the UI**. Live is enabled as #175 does it:
on the Mac, by SYSTEM MAINTAINENCE, on the user's OK, never from the UI. · Builds on #175 and
ADR-0023 (the login).

## Context

Today (`main` f17b6e7, #175 and #174) each backend process trades **one** Alpaca account,
chosen by `ALPACA_ACCOUNT_MODE` in its environment, with its own database (`trading.db` for
paper, `trading-live.db` for live), its own keys, a startup check and a trader lock. CODE
REVIEWER's round 4 on #175 pinned "one Alpaca account per process and per database". The
code is single-account throughout: the Alpaca client, the ledger, the order paths, the
`trade_updates` listener, the fee reconciler, the QQQ expiry booking, the kill-switch task
registry and every strategy's store read one account's settings.

## Decision (proposed)

### 1. Two processes, one service, one dashboard (recommended)

Run **two backend processes** under one service (one LaunchAgent, or one supervisor that
starts both):

- **paper**: `ALPACA_ACCOUNT_MODE=paper`, `trading.db`, the paper keys, as today;
- **live**: `ALPACA_ACCOUNT_MODE=live`, `trading-live.db`, the live keys (entered by the
  user only), listening on `127.0.0.1` only (a separate port, never reachable from the LAN).

The **paper process is the front door**: it serves the UI, handles the login (ADR-0023) and
proxies `/live/api/...` and the live WebSocket to the live process with an internal token
(same handling as ADR-0023's other tokens). The live process accepts only that token, plus
its own monitor token.

Each process keeps everything it has today, with no shared state: its own executors, keys,
ledger, reconciler, fee and expiry booking, `trade_updates` listener, kill registry and
trader lock (per database file). Alpaca's rate limit applies per account, so two accounts
mean two budgets (to confirm with Alpaca).

**Rejected: one process trading both accounts.** It would mean making every broker module,
store and background task account-aware (weeks of work, and the highest-risk kind of
change: a missed account parameter routes a real order to the wrong account). Two
processes give the isolation for free, and #175's per-process checks already enforce it.

### 2. Data

Separate databases, as now (`trading.db`, `trading-live.db`). **No account column** in one
database: the separation is what makes a paper row unable to reach a live decision.

### 3. The dashboard

- Every screen shows both accounts **side by side**, clearly labelled: PAPER (grey) and
  LIVE (red, "real money"). Strategy cards, positions, P&L, the journal and the calendar are
  per account.
- **No combined P&L** that adds paper and real money together; totals are per account.
- The front door reads the live process through its proxy; if the live process is down or
  its startup check failed, the LIVE side says so and the paper side is unaffected.

### 4. Strategies and their settings (per account)

- Each strategy runs **one worker per process**, so one in paper and one in live.
- **Independent settings** (the user: "live will have separate settings for strategies
  running"): each account has its own strategy parameters, allocation and choice of which
  strategies run. The two accounts don't have to agree, so there's no paper-vs-live
  mismatch alert.
- **Storage, per process:**
  - **Strategy parameters** (`XSP_FLY_*`, `QQQ_SPREAD_*`): paper reads `backend/.env` as
    today; live reads its own `backend/live-settings.env`. The live keys stay separately in
    the user-created `backend/.env.live` (ADR-0023 / #175), which is never written by the
    app.
  - **Allocation and which strategies run** (activation, Pause/Stop, halts): already in each
    process's database, so they're per account by construction.
  - ADR-0008 extends naturally: **each process is the only writer of its own settings file
    and its own database.**
- **UI:** every Strategies and Allocation view, and the settings screen, has a PAPER and a
  LIVE tab; a save goes to that account's process (the live one through the front door's
  proxy). Live saves need the login and a "real money" confirmation.
- **Not editable from the UI for live:** the account mode and keys (#175), and the
  **quantity caps** (1 fly / 1 spread). Raising real-money size stays a Mac-side change by
  SYSTEM MAINTAINENCE on the user's OK, like the mode.
- **Shared:** nothing that trades. Display preferences only (theme, layout).
- **Background jobs that only need data run once, in the paper process:** the one-minute
  market archive and the daily backtest refresher. Account jobs run per process: the fee
  reconciler, the QQQ expiry booking, the `trade_updates` listener, startup recovery.
- **Tastytrade (the user's fallback):** the user approved one short, read-only probe of a
  second Tastytrade session, after hours, quotes only, no orders (BACKEND runs it once). If
  a second session works, each process has its own. **If it isn't allowed, LIVE uses
  PAPER's quotes:** the live process reads quotes, chains and bars from the paper process
  over the internal token (as the XSP refresher reads bars today), with one Tastytrade
  session in total. The cost of that fallback: with the paper process down, live can't price
  new entries and loses its own quote checks; XSP's resting broker stop-limits at Alpaca and
  QQQ's hold-to-expiry still protect open live positions, and an alert fires.

### 5. The kill switch

- **Per account**: "Kill PAPER" and "Kill LIVE", each sent to its own process. A live kill
  can never touch paper and vice versa, because they are different processes with
  different keys.
- **"Kill all"** sends both; each reports its own result.

### 6. Turning live on and off (no UI switch)

- **Live is enabled on the Mac, never from the UI** (#175's rule, unchanged). SYSTEM
  MAINTAINENCE, on the user's OK and outside market hours, installs or starts the live
  process with its environment (`ALPACA_ACCOUNT_MODE=live`, the user-entered keys). Turning
  live off is the reverse: stop the live process after hours, once the live account is flat
  (or after Kill LIVE).
- The dashboard only **shows** whether the live process is running, its startup check and
  its trader state; it has no control that starts, stops or enables it. The monitor and
  internal tokens can't either.
- With the live process stopped, the dashboard shows LIVE as "not running" and paper is
  unaffected.

### 7. What stays from the live-mode work

The startup check (keys, host, `/v2/account`, the DB stamp, options approval), the 1/1
caps, the masking, the login (ADR-0023) and the monitor token all stay, per process.

## Phased plan

| Phase | What | Effort (rough) |
| --- | --- | --- |
| 0 | The login (ADR-0023), which BACKEND is building now; needed either way | in progress |
| 1 | The Tastytrade concurrent-session probe (user-approved, run once by hand) | hours |
| 2 | Two processes under one service; the live process on 127.0.0.1; the front-door proxy with the internal token; per-process settings files; the quotes-from-paper path if the probe fails; SYSTEM MAINTAINENCE's restart and checks for both | 3–4 days |
| 3 | The dashboard: side-by-side PAPER / LIVE, per-account totals, the live-down state, Kill PAPER / Kill LIVE / Kill all; per-account Strategies, Allocation and settings tabs | 3–4 days (FRONTEND, BACKEND) |

Each phase is its own PR with review. Live money stays off (the live process isn't started)
until phases 2 and 3 are reviewed and the user gives SYSTEM MAINTAINENCE the OK to start it.

## Risks

- **Tastytrade sessions:** two concurrent sessions on one login may not be allowed (phase
  1 decides).
- **Mac resources:** two backend processes roughly double the app's memory and CPU (each is
  ~80 MB RSS today). PaperNest keeps priority; SYSTEM MAINTAINENCE measures and reports.
- **Confusion between accounts:** strong labels everywhere, no combined P&L, separate kill
  buttons, and separate alert prefixes ([PAPER] / [LIVE]).
- **The front door is a single point of access:** if the paper process is down, the
  dashboard is down too, though the live process keeps trading and managing its positions.
  Kill LIVE must still be reachable: the live process can also be killed through SYSTEM
  MAINTAINENCE's runbook.
- **Two processes to restart and keep in step** (the same `main`, restarted together, after
  hours).

## The user's answers (2026-12-22, via the PM)

1. **Layout:** side by side, PAPER and LIVE cards, each with its own P&L; no combined total.
2. **Signals:** live has its own strategy settings; no mismatch alert (section 4).
3. **Tastytrade:** if two sessions aren't allowed, live uses paper's quotes (section 4).
4. **The probe:** approved: one short, read-only second-session test after hours, quotes
   only, no orders.
5. **No UI switch** (section 6).
