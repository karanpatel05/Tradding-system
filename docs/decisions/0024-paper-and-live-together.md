# ADR-0024: Paper and live trading together, with a guarded LIVE switch in the dashboard

Status: **Proposed** (design only; nothing built). · Date: 2026-12-22 · Source: the user's
requirement, relayed by the PM: one background service running the paper and the live
account at the same time, shown in one dashboard, with a LIVE on/off switch in the UI and
safeguards (only when the live account is flat and outside market hours; re-enter the
password; type CONFIRM) · Amends: the live-mode spec and #175's "never switchable from the
UI" rule (see section 6); builds on ADR-0023 (the login).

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

### 4. Strategies

- Each strategy runs **one worker per process**, so one in paper and one in live.
- **Signals:** each process computes its own signal from Tastytrade data. They should agree
  (the same rules, the same data), but nothing forces it; a disagreement is logged, never
  traded on across accounts.
- **Sizing per account:** live capped at 1 XSP fly and 1 QQQ spread (the user's caps),
  paper as today.
- **Tastytrade:** two processes means two Tastytrade sessions and two DXLink streams on one
  login. Whether that is allowed is **unverified** (ADR-0009's concurrent-session check is
  still pending). This must be checked first, by a user-approved probe. If it isn't
  allowed, the live process reads market data from the paper process (as the XSP refresher
  already reads bars), which adds a dependency: the live side then can't trade when the
  paper process is down.

### 5. The kill switch

- **Per account**: "Kill PAPER" and "Kill LIVE", each sent to its own process. A live kill
  can never touch paper and vice versa, because they are different processes with
  different keys.
- **"Kill all"** sends both; each reports its own result.

### 6. The LIVE switch in the UI (with the user's safeguards)

- **What it switches:** live **trading** on or off, meaning whether the live process may
  open new positions. It does **not** switch the account or the keys: the live process
  always runs in live mode (env-only, as #175 requires); the switch is a runtime gate in the
  live process, persisted in `trading-live.db`. #175's rule that the **account mode** is never
  switchable from the UI still holds; what the user is overriding is that **live trading**
  could only be turned on by an environment change and a restart.
- **Safeguards, all checked on the server, not only in the UI:**
  - only when the live account is **flat** (no positions, no working orders, no
    `shares_open`) and **outside market hours** (and outside the entry windows);
  - the user **re-enters the password** (verified again by the server, not the session
    cookie alone);
  - the user **types CONFIRM**;
  - never through the monitor token or the internal tokens (non-GET, 403);
  - a failed startup check keeps it off.
- **Turning it off:** allowed under the same conditions; since the account must be flat,
  there is no open position to manage. In an emergency with a position open, the user
  presses **Kill LIVE**, not the switch.
- **After a restart:** the persisted state is kept (the user's choice stays), unless the
  startup check fails.
- **Audit:** every switch attempt, allowed or refused, is written to the live journal with
  the time, the result and the reason, and alerts.

### 7. What stays from the live-mode work

The startup check (keys, host, `/v2/account`, the DB stamp, options approval), the 1/1
caps, the masking, the login (ADR-0023) and the monitor token all stay, per process.

## Phased plan

| Phase | What | Effort (rough) |
| --- | --- | --- |
| 0 | The login (ADR-0023), which BACKEND is building now; needed either way | in progress |
| 1 | The Tastytrade concurrent-session probe (user-approved, run once by hand) | hours |
| 2 | Two processes under one service; the live process on 127.0.0.1; the front-door proxy with the internal token; SYSTEM MAINTAINENCE's restart and checks for both | 2–3 days |
| 3 | The dashboard: side-by-side PAPER / LIVE, per-account totals, the live-down state, Kill PAPER / Kill LIVE / Kill all | 2–3 days (FRONTEND, BACKEND) |
| 4 | The LIVE switch with its server-side safeguards and audit | 1–2 days |

Each phase is its own PR with review. Live money stays off (the switch, or the live process
not started) until phase 4 is reviewed and the user turns it on.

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

## Open questions for the user

1. Is the side-by-side layout right, or a toggle between PAPER and LIVE views?
2. Should signals that disagree between the two processes alert, or only log?
3. If two Tastytrade sessions aren't allowed: should the live process read data from the
   paper process (a dependency), or should paper stop while live trades?
