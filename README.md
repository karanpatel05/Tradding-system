<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/logo-stacked-on-dark.svg">
  <img src="docs/brand/logo-stacked-on-light.svg" alt="KESHA Capitals logo" height="96">
</picture>

# KESHA Capitals

**Multi-Strategy Automated Trading System**

This is an automated options-trading system with its own web dashboard, running with real
money on its owner's Mac. Each trading day it checks the market calendar, reads the account
balance, decides whether there is a trade, sizes it, places the order, follows it to
settlement and records the result, with no one at the keyboard. The interesting engineering
is in the failure cases: lost replies, restarts in the middle of a trade, bad prices and
early market closes. When something is uncertain, the system is built to look it up or wait
before it sends another order.

### How it fits together

```mermaid
flowchart TD
    prices["Tastytrade<br/>live prices"]
    subgraph service["Trading service (FastAPI)"]
        strategies["Calendar and<br/>strategies"]
        sizing["Sizing and limits"]
        orders["Order execution"]
        ledger["Trade records"]
        strategies --> sizing --> orders --> ledger
    end
    broker["Alpaca<br/>broker"]
    db[("SQLite")]
    dashboard["React dashboard<br/>Monitoring"]
    backtests["Daily backtests"]
    prices --> service
    orders -->|orders| broker
    broker -->|fills| ledger
    ledger --> db --> dashboard
    prices ~~~ backtests
    backtests --> dashboard
```

### One trading day

This is the QQQ strategy. Dashed boxes are the safe exits, where nothing is traded.

```mermaid
flowchart TD
    open["Is the market<br/>open today?"]
    snap["9:30 am<br/>Save balance"]
    size["10:30 am<br/>Set trade size"]
    signal["Up or down in<br/>the first hour?"]
    order["Place the order"]
    hold["Order filled<br/>Hold to expiry"]
    settle["Settle the result"]
    book["Update journal<br/>Fees next day"]
    x1["Market closed<br/>No trade"]
    x2["Paused, or limit<br/>is 0: no trade"]
    x3["No signal<br/>No trade"]
    x4["Not filled<br/>Order cancelled"]
    open -.-> x1
    open --> snap --> size
    size --> signal
    size -.-> x2
    signal -.-> x3
    signal --> order
    order --> hold --> settle --> book
    order -.-> x4
    classDef exit stroke-dasharray: 5 5
    class x1,x2,x3,x4 exit
```

### Engineering highlights

- **No blind retries.** Every order carries its own id. If a reply is lost, the retry reuses
  that id, and the system finds the order that already exists
  ([`orders.py`](backend/app/broker/orders.py)).
- **Only one trader at a time.** A lock turns a second copy of the app into a read-only
  observer ([`trader_lock.py`](backend/app/engine/trader_lock.py),
  [ADR-0005](docs/decisions/0005-single-trader-lock.md)).
- **The right account, or no trading.** At startup it checks that the keys, broker address,
  account and database all match ([`account_mode.py`](backend/app/broker/account_mode.py)).
- **Restarts are expected.** It compares its records with the broker's when it starts, then
  resumes the strategies that were on ([`recovery.py`](backend/app/engine/recovery.py)).
- **Protection that lives at the broker.** The iron fly strategy's stop orders rest at Alpaca,
  so they don't depend on this app staying up
  ([ADR-0006](docs/decisions/0006-broker-stop-limits.md)).
- **Two calendars, cross-checked.** Each morning it compares its exchange calendar with the
  broker's. If they disagree, the earlier close wins
  ([`calendar_check.py`](backend/app/services/calendar_check.py)).
- **Real costs.** Estimated fees are replaced with the broker's actual fees the next day
  ([`fee_reconciler.py`](backend/app/services/fee_reconciler.py),
  [ADR-0012](docs/decisions/0012-book-real-alpaca-fees.md)).
- **Tested on every change.** More than 2,000 automated tests run on each pull request
  ([`ci.yml`](.github/workflows/ci.yml), [`backend/tests`](backend/tests)).

## Details

A local trading app that runs two same-day (0DTE) options strategies:

- **QQQ first-hour credit spread** (`qqq_credit_spread`);
- **XSP iron fly** (`xsp_iron_fly`).

**Orders** go to **Alpaca**. **Market data** (quotes, option chains, candles) comes only
from **Tastytrade** (DXLink). The app runs on a Mac as a LaunchAgent and serves its own
dashboard.

The app **trades a live (real-money) Alpaca account** (#175, ADR-0023). It only touches the
orders it tagged itself, with the `tsys-` client id prefix. At the time of writing
(2026-12-24), QQQ is the only strategy taking trades, and XSP's live cap is 0. Both are
dashboard settings (see [Sizing, caps and allocation](#sizing-caps-and-allocation)).

The design decisions are in [`docs/decisions/`](docs/decisions/) (the ADRs). The module
map is in [`docs/architecture/overview.md`](docs/architecture/overview.md), and who owns
what is in [`docs/architecture/ownership.md`](docs/architecture/ownership.md).

## Stack

```
backend/   FastAPI, async SQLAlchemy on SQLite, httpx (Alpaca), the tastytrade SDK (data)
  app/
    auth/        password login, sessions, the monitor and refresher tokens (ADR-0023)
    broker/      Alpaca orders (tagged), the account mode, the app-owned ledger
    engine/      per-strategy workers, the trader lock (ADR-0005), the kill switch
    strategies/  BaseStrategy, plus qqq_credit_spread/ and iron_fly/ (XSP)
    services/    the trading calendar, fund allocation, fees, positions, journal,
                 the minute archive and chart data
    routers/     the dashboard, strategies, chart, journal, system and websocket APIs
frontend/  React + Vite: the dashboard (operator console)
scripts/   run_live.sh, install_autostart.sh, install_backtest_refresh.py
deploy/    backtest-refresher.sh
```

## Live mode and access

- **The account mode** comes from `ALPACA_ACCOUNT_MODE` (`paper` | `live`). It is set in
  the process environment by the LaunchAgent, never from the dashboard (#175).
  - In live mode the app uses its own database, `backend/trading-live.db`, stamped with
    the mode and the account it belongs to. A startup check refuses a database, keys or
    host that don't match.
  - The live keys are entered by the user only, in a git-ignored file. The paper database,
    `backend/trading.db`, is kept as an archive.
  - Only the live service opens these two files (ADR-0029). Any other process stops with a
    message; give it a copy under another name.
- **The password login** is required in live mode (ADR-0023).
  - It covers every route and the WebSocket. Only `GET /health`, the login routes
    (`/api/session`, login and logout) and the dashboard's own page and assets stay open.
    `/health` returns nothing sensitive.
  - Set, check or clear the password from the CLI only:

    ```bash
    cd backend && ../.venv/bin/python -m scripts.set_password   # --status, --clear
    ```
- **The read-only monitor token** (ADR-0023) lets the monitoring sessions read an exact
  list of GET routes, for example the account, positions, orders, strategies and system
  status. It is rate-limited to 120 requests a minute.
  - Use it only through the helper, which reads the token from its 0600 file and never
    prints it:

    ```bash
    cd backend && ../.venv/bin/python -m scripts.monitor_get /api/system/status
    ```

  - Every write and the kill switch are refused with the token.
- **The kill switch** (Emergency stop in the toolbar, `POST /api/kill`):
  - it cancels every strategy worker and flattens only the app's own tagged orders and
    positions;
  - it reports `fully_flat`;
  - **known risk, accepted 2026-12-26:** it closes a QQQ spread with two market orders, the
    short's buy-back first, then the long's sale, without waiting for the first to fill. If
    only the long fills, the short is left without its protection and its loss is not
    limited. The kill's reply and an alert say so at once: check Alpaca and close it there;
  - afterwards, a read-and-alert check reconciles QQQ's unsettled orders. It never sends
    a new order.
  - One case leads to a later order: a kill with delivered QQQ shares out of hours sells
    the app's lot at the next session's open, from 09:30:05 ET.

## Strategies

### QQQ first-hour credit spread

The code is in `backend/app/strategies/qqq_credit_spread/`. It always **holds to
expiry** (ADR-0022).

- **10:30 ET entry.** It reads the completed first hour:
  - a green hour sells a $1 put spread;
  - a red hour sells a $1 call spread;
  - a flat hour is a no-trade day.
- **Pricing.** It prices at the natural credit, with a brief +1¢ improvement first
  (ADR-0016, 0017, 0021). Stub or missing quotes and bars are re-checked until clean.
  It keeps working until filled, or until 15:00 (12:50 on a half day).
- **No close order.** Every spread is held through the close.
  - From about 15 minutes before the close (15:45, or 12:45 on a half day), Alpaca
    liquidates near-the-money 0DTE positions itself. The app watches from 15:44 (12:44)
    and books Alpaca's fills.
  - At 16:04 (13:04) the day is classified from the last minute's close.
    - Expires worthless, or max loss: the P&L is marked **provisional** until the next
      morning's booking confirms Alpaca's actual outcome.
    - A pin, or a close that can't be read: there is no provisional figure. Shares may be
      delivered. The next morning's booking settles it, or flags the shares for attention
      (ADR-0022).
  - A pin day that delivers shares shows a red banner. The app never trades the shares
    unless you press Kill.
- **Kill on a held day.**
  - From 15:44 to the close it flattens at market.
  - From the close to 16:04 it defers to the classification.
  - With delivered shares it closes the app's own lot. Out of hours it does that at the
    next session's open.
  - The details are in ADR-0022.
- **Fees.** It books an estimate of $0.04 per contract per fill. Alpaca's actual fees
  replace it the next day (ADR-0012).

### XSP iron fly

The code is in `backend/app/strategies/iron_fly/`. XSP options are cash-settled and
European: no assignment and no shares.

- **09:45 ET entry.** It sells an at-the-money iron fly with 10-point wings, as one
  net-credit order.
  - It uses a 15 s price walk down to the natural, then the live natural (ADR-0016, 0017,
    0021).
  - It re-centers on spot before any fill (ADR-0019).
  - The entry cutoff is 15:00, or 12:30 on a half day (ADR-0018).
- **Stops.** Each short has a stop at 1.5× its entry.
  - The stop rests at Alpaca as a stop-limit (ADR-0006).
  - If the broker stop fails, the app takes over at the fresh mid (ADR-0011).
- **Daily-loss halt.** Entries halt at −$1,000 × flies.
- **Settlement.** Anything still open settles at the close against SPX/10, at intrinsic.
- **Fees.** It books an estimate of $0.61 per contract per fill, replaced by Alpaca's
  actual fees the next day.

## Sizing, caps and allocation

- **Allocation.** The Allocation screen splits the account's equity between the
  strategies, in percent (ADR-0004).
  - At 09:30 ET each trading day the app freezes a snapshot of equity, each strategy's fund
    and its position.
  - A change applies from the next snapshot.
- **The position** is the fund divided by the unit, rounded down:
  - XSP: **$3,000 per fly**;
  - QQQ: **$1,000 per spread**.
- **The minimum rule.** A positive fund below one unit trades **1** unit, never more than
  1 by this rule.
- **Caps (ADR-0025).** The day's quantity is `min(position, cap)`.
  - Caps are editable from the dashboard. Each change needs the login and a "real money"
    confirmation, is validated by the server, and is audited with an alert.
  - A change applies from the next entry that hasn't started. It never resizes an open
    position.
  - A cap of 0 means the strategy opens nothing.

## Calendar: every trading day is traded (ADR-0027)

- **One calendar.** A single NYSE calendar (`services/trading_calendar.py`) decides which
  days trade and when they close.
  - It is backed by `exchange_calendars` XNYS, with **explicit bounds**: from before the
    earliest backtest data to two years ahead.
  - It is rebuilt each day.
  - An alert fires each morning if the date 30 days ahead is out of range.
  - Holiday-rule changes arrive with a library version bump.
- **Half days** (13:00 closes) are traded, live and in the backtests. Each strategy's
  times are taken from the session close.
- **The morning cross-check** against Alpaca's own calendar
  (`services/calendar_check.py`) alerts on any difference, and the earlier close wins.
- **Safety skips remain.** A calendar day is never skipped, but these still are:
  - a Pause or a cap of 0;
  - an unreadable fund snapshot;
  - a late start;
  - QQQ no-signal days;
  - XSP's data holds and its daily-loss halt.

## Dashboard

- **Addresses:** `/` and `/dashboard` both open the dashboard, or the login first. Either can be bookmarked.
- **Overview:** the market board, account figures, and strategy activity and health.
- **Positions:** what's open now, and today's results by strategy. Each shows gross,
  fees and net. Fees are labelled *est.* until Alpaca's actual fees replace them the next
  day.
- **Chart (ADR-0028):**
  - candles with QQQ and XSP as the default panes; SPX is in symbol search;
  - each strategy's **risk band** overlay (strikes, breakevens, entry), a P&L badge, and
    today's **P&L line**. The line is sampled once a minute into `pnl_samples`.
  - P&L is the same figure Positions shows: realized after fees, plus open before the
    fees to close.
- **Strategies:**
  - each strategy has an **On/Off** switch and an editable cap;
  - its **Details** have three tabs: *Rules & sizing*, *Performance* and *Backtests*.
- **Allocation:** the percent split and today's frozen snapshot.
- **Journal:** a month calendar of each day's P&L **by strategy**, net of fees, settled or
  provisional.
- **Connections:** the Tastytrade data and Alpaca account status.

The UI isn't the safety layer: the backend enforces every check, and order-changing
actions keep their confirmation dialogs.

## Backtests

- **One job, three updates.** The LaunchAgent `com.tradingsystem.backtest-refresh`
  (`deploy/backtest-refresher.sh`) keeps the QQQ and XSP backtests and the Backtests tab current.
  - It publishes after each close: QQQ at close + 60 min, XSP at close + 75 min, the
    Backtests tab at close + 90 min.
  - It catches up after sleep or login.
  - It reads its list of jobs only when it starts: restart it after adding one.
  - Install it with `python3 scripts/install_backtest_refresh.py --install`, outside
    market hours.
- **The data sources:**
  - QQQ: Alpaca minute bars from February 2024;
  - XSP: Alpaca option bars, plus XSP 5-minute bars and the SPX close (settlement =
    SPX/10) from Tastytrade, read through the running app's `/api/market/bars`. The
    refresher needs the app to be up.
- Half days are included (ADR-0027).

## Running and operations

- **The live service** is the LaunchAgent `com.tradingsystem.web`. It runs an installed
  copy of `scripts/run_live.sh`.
  - It runs the **released** commit (ADR-0030) from its own detached worktree next to
    the repo, at every start, including after a crash or reboot. It never contacts
    GitHub, so a merge alone changes nothing live. Local changes there are discarded on
    start.
  - The release record is `~/Library/Application Support/TradingSystem/released`. Only
    SYSTEM MAINTAINENCE moves it, on the user's OK, with
    `<repo>-live/scripts/release_live.sh status | release <commit> | rollback --to <commit>`.
  - It rebuilds the UI when the commit changes, and serves on port 8765.
  - Install it with `scripts/install_autostart.sh`.
- **Releases and restarts** are done only by the SYSTEM MAINTAINENCE session, on the
  user's OK, and never from 09:30 ET until the session close + 65 minutes: 17:05 ET on a
  normal day, 14:05 ET on a half day (ADR-0007). This covers the XSP settlement read and
  the backtest publish. A release also waits for a running backtest refresh. After a
  restart, `/health` must show `trader: true`.
- **One trader per database.** A file lock makes a second process an observer, with no
  orders (ADR-0005).
- **Only the live service writes** the settings (ADR-0008). Writing the database will be
  covered as well once ADR-0008's phase 2b is built.
- **Storage** stays SQLite.
  - The Docker/cloud plan (ADR-0020, #146) is parked.
  - The PostgreSQL plan (ADR-0026, draft #203) is parked; the user kept SQLite.
- **Code changes** go through PRs only (ADR-0007):
  - VERSION CONTROL is the reviewer of record and the only one who merges, on the user's
    OK;
  - CODE REVIEWER reviews trading code.

## Develop and test

Work in a git worktree with its own copy of `backend/.env` and a scratch database. Never
use the live service's files.

```bash
cd backend
../.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
DATABASE_URL=sqlite+aiosqlite:///./_scratch.db ../.venv/bin/python -m pytest -q
```

Run a full suite under `nice -n 19`, one at a time across sessions.

```bash
cd frontend
npm install
node --test $(find src -name '*.test.mjs')
npm run build
```

## Adding a strategy

Implement a `BaseStrategy` subclass and register it in
`backend/app/strategies/registry.py`. For the chart overlay, set `chart_symbols` and
override `chart_session` and `chart_overlay` (ADR-0028). For the fund split, add a unit
size in `services/fund_allocation.py`.
