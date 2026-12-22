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
- **UI:** see section 8 (the user's screens). A save goes to that account's process (the
  live one through the front door's proxy). Live saves need the login and a "real money"
  confirmation.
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
- This is about the live **process**. Turning a single strategy on or off for LIVE, while
  the process runs, is a UI switch with guards (section 8).

### 7. What stays from the live-mode work

The startup check (keys, host, `/v2/account`, the DB stamp, options approval), the 1/1
caps, the masking, the login (ADR-0023) and the monitor token all stay, per process.

### 8. The user's screens (2026-12-22, via the PM)

The user: one Strategies section with each strategy's detail and performance, an **on/off
button** and **which account(s) to trade it on, more than one allowed**; both accounts on
**Home**; a new **Positions** section below Home; **Allocation** for both accounts.

**The account selector fits two processes; no new model.** "Strategy S trades on account
A" is exactly "S is activated in A's process", which each database already stores
(`strategy_state.status`, resumed after a restart by `_resume_active_workers`). So:

- **PAPER on / LIVE on are two independent switches per strategy.** "Both" means both are
  on: one worker in each process, each with its own settings, sizing, ledger and P&L.
- **On** = `POST /api/strategies/{key}/activate` (paper) or `/live/api/strategies/{key}/activate`
  (live, through the front door). **Off** = the existing `/{key}/stop`, which is **Pause**:
  no new entries, an open position is managed to its normal close (for QQQ, held to expiry
  per ADR-0022). Off never flattens; Kill does.
- **No "assigned strategies" list and no account column** are added: the per-process
  activation state *is* the assignment. This keeps a paper row unable to reach a live
  decision, and keeps the one-process-two-accounts design rejected (section 1).

**Turning a strategy on for LIVE (real money) from the UI** is allowed, with these guards:

1. The login (ADR-0023); the monitor and refresher tokens can't (they are GET-only).
2. A **"real money" confirmation** naming the strategy and the live cap ("Start XSP iron fly
   on LIVE, real money, 1 fly at most?"). Turning it off needs no confirmation.
3. **Only while the live process is running** and its startup check passed. Otherwise the
   LIVE switch shows "LIVE not running" and is disabled; the front door never queues it.
4. **Only strategies that have a live cap** (today: the XSP fly, 1, and the QQQ spread, 1).
   The live process refuses to activate any strategy without one (409, "no live cap set").
   Adding a strategy to live therefore needs a Mac-side cap first.
5. The live process enforces all of this itself; the UI guards are a convenience, not the
   check.

**Caps stay Mac-only for live** (section 4): the UI shows them read-only on the LIVE side.
**Kill stays per account** (section 5): Kill PAPER, Kill LIVE, Kill all.

**Two accounts, not N.** "Several accounts per strategy" means PAPER and LIVE: this ADR
supports exactly two processes. The UI takes the account as a prop, so a third account
later would be a new ADR (another process, port and proxy prefix), not a UI rewrite.

**Order routing (`ENABLE_LIVE_ORDERS`) is per process.** Paper keeps today's API-tab control.
For LIVE it is read-only in the UI, set on the Mac like the mode and the caps.

**The four screens.** The front door stays a plain proxy: the UI calls `/api/...` and
`/ws` for paper and `/live/api/...` and `/live/ws` for live, and draws each side on its own,
so one side failing never hides the other. The proxy passes paths, bodies and WebSocket
close codes (4401/4403) through unchanged, so the same components work behind it. Market
data (`/ws/market`, quotes, the overview) stays paper-only. No combined totals anywhere.

FRONTEND's build (its review, 2026-12-22): an account-scoped client (`api.account("paper" |
"live")`, per-account caches and sockets, defaulting to paper) and an `account` prop on the
existing components, with PAPER (grey) / LIVE (red) headers in place of the single mode
badge. Home puts **LIVE first** (left, or on top when narrow); when the live process isn't
running its column collapses to one line, "LIVE not running (started on the Mac only)".
Strategies keeps one panel per strategy, with a "Paper ● Running" and a "Live ○ Paused" chip,
each its own on/off.

| Screen | What it shows | Source, per account |
| --- | --- | --- |
| **Home** | Two account cards, PAPER and LIVE: equity, cash, buying power, day P&L, MTD, YTD, trader state; LIVE also shows "running / not running" and its startup check | `GET /api/account`, `/api/system/status`; MTD/YTD from the ledger (below) |
| **Positions** (new, below Home) | A summary line: strategies running, per account ("PAPER 2 running · LIVE 1 running"). Grouped by account, then strategy: each strategy row shows running/paused, today's P&L, MTD and YTD, and expands to its legs (contract, side, qty, entry, mark or exit, P&L). Account subtotals for today, MTD and YTD. MTD/YTD sit on the strategy-per-account row, not on each leg, because 0DTE legs open and close the same day (to confirm with the user) | `GET /api/strategies/live-positions`, `/api/positions`, per-strategy summary |
| **Strategies** | One list of strategies. Each row: PAPER and LIVE switches, status per account, today/MTD/YTD per account. The detail view: settings, risk and performance with a PAPER / LIVE tab (backtests are account-free, shown once) | `GET /api/strategies`, `/{key}`, `/{key}/performance`, `/{key}/risk` |
| **Allocation** | Both accounts in one view, two columns: each strategy's percent of **that** account's equity, and the dollar amount; each column sums to at most 100% on its own | `GET/PUT /api/allocation` per process |

**Data model for performance, MTD and YTD:** each process computes its own figures from its
own `trades` table and strategy session tables, as it does today
(`strategy_summary.py`: `month_to_date`, `year_to_date`, ET session dates). Live starts
from its fresh database, so live YTD begins at the first live trade; the screens say "since
<first live day>". Open positions add their unrealised P&L to "today" only, never to
MTD/YTD until booked, the same rule on both sides. Nothing is summed across accounts.

## Phased plan

| Phase | What | Effort (rough) |
| --- | --- | --- |
| 0 | The login (ADR-0023), which BACKEND is building now; needed either way | in progress |
| 1 | The Tastytrade concurrent-session probe (user-approved, run once by hand) | hours |
| 2 | Two processes under one service; the live process on 127.0.0.1; the front-door proxy with the internal token; per-process settings files; the quotes-from-paper path if the probe fails; SYSTEM MAINTAINENCE's restart and checks for both | 3–4 days |
| 3a | BACKEND: the live process's "no live cap" activation refusal, with tests. MTD/YTD and the running count come from the existing per-process endpoints through the proxy | ½–1 day |
| 3b | FRONTEND: the account-scoped client, hooks and sockets (no visible change) | ~1 day |
| 3c | FRONTEND: Home (two columns, LIVE first), the Positions section, the toolbar PAPER + LIVE pills | ~1.5 days |
| 3d | FRONTEND: Strategies chips with the real-money confirm, the detail PAPER/LIVE tab, Allocation and Settings per account | ~1.5 days |
| 3e | FRONTEND: Kill PAPER / Kill LIVE / Kill all, and the live-down and check-failed states | ~½ day |

3b–3e can start on paper only, previewed with a DB copy per process, (the LIVE side shows "not running") before phase 2 lands. Each phase is its own PR with review. Live money stays off (the live process isn't started)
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
- **A UI switch that starts real money:** the LIVE strategy switch is guarded by the login,
  a confirmation, the live process running and a Mac-set live cap, all enforced by the live
  process itself (section 8).
- **Two processes to restart and keep in step** (the same `main`, restarted together, after
  hours).

## The user's answers (2026-12-22, via the PM)

1. **Layout:** side by side, PAPER and LIVE cards, each with its own P&L; no combined total.
2. **Signals:** live has its own strategy settings; no mismatch alert (section 4).
3. **Tastytrade:** if two sessions aren't allowed, live uses paper's quotes (section 4).
4. **The probe:** approved: one short, read-only second-session test after hours, quotes
   only, no orders.
5. **No UI switch** (section 6).
6. **Screens** (section 8): Strategies with on/off and multi-account selection, both
   accounts on Home, a Positions section, Allocation for both accounts.
