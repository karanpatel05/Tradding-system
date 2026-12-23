# Multi-Strategy Automated Trading System (Alpaca paper orders, Tastytrade data)

Runs trading strategies with **orders routed to an Alpaca paper account** (paper-locked in
code; live Alpaca is a deliberate future code change) and **Tastytrade for market data
only** (quotes, option chains, history; OAuth personal grant). The Alpaca paper account
may be shared with other tools: the app only touches orders it tagged (`tsys-`
client_order_id). Includes a live engine, dashboard, journal and daily backtests of both
strategies. The Strategies tab lists the QQQ first-hour credit spread and the XSP 0DTE iron
fly (cash-settled), plus three "Coming Soon" placeholder slots (`strategy_2`–`strategy_4`);
the old research strategies were removed on 2026-12-15 (#147).
The former SPY 0DTE iron fly was removed from the app on 2026-12-09 (ADR-0013); its past days stay
visible in the journal and calendar. Runs as a local web app, a macOS LaunchAgent service, or a
hosted Docker stack.

## Team work log (Codex)

*Historical log from the Codex handoff (2026-12-04 to 2026-12-07). The sections below it
describe the system as it runs now.*

### State at the handoff

- Live SHA `193402b`, supported by the live checkout and the latest launcher serving
  marker. At 2026-12-04 22:48 ET, `GET /health` returned HTTP 200, `status=ok`,
  `trader=true` and `settings_writable=true`. The endpoint exposes no running SHA.
- Main SHA `193402b1b3ec3929e4afb82531b1198cdbb51dc1`, fetched December 4 at 22:48 ET.
  Backend and frontend CI passed on this commit.
- Open PR #67 at `345a386a0baffef6fe4574b8a6c9215deff333d5` has green CI. Codex
  (acting as reviewer) requested changes; its five findings are recorded below and
  are not yet verified by the team's CODE REVIEWER. Open PR #68 contains this README
  handoff on `codex/pm-handoff-2026-12-04`, pending its review and CI.
- Pending user decisions include the QQQ option B proposal (start staged closing
  at 15:40 ET, with 15:50 as the backstop), and eventual merge, deployment and live
  repair approvals. QQQ currently uses the 15:50/15:55 schedule and $1.00 close cap.
- On hold are ADR-0008 phase 2b and the concurrent Tastytrade-session rerun.
  The rerun did **not** run in its Mon 2026-12-07 17:15 ET slot: the team was
  paused and the PM disabled the kickoff. Status: on hold, to be rescheduled with
  the user.
  The first documented writable-settings observation was December 3 at 23:42 ET.
  The two health observations on 2026-12-04 (17:40 and 22:48 ET) do not establish
  continuous full-day evidence.
  The observer-start alert prerequisite is deployed.
- Known follow-ups are the PR #67 findings below, duplicate `.strat-approx` CSS,
  the poll-error tooltip wording "Live P&L unavailable", the dead preview-test
  xfail branch, and the QA script's CLOSE-pairing nit.
- Documentation follow-ups belong to ARCHITECT and QA. The architecture overview
  omits recent QQQ broker-liquidation handling, and the regression catalog still
  lists shipped settings and liquidation fixes as open gaps. QA aligns the
  catalog's Tastytrade rerun entry with the on-hold status above.

### 2026-12-04 22:49 ET — README handoff PR opened

- What: VERSION CONTROL opened PR #68 from `codex/pm-handoff-2026-12-04`.
  Initial documentation commit `e56461e` is based on main `193402b`.
- Why: Give the team a current handoff and preserve Codex's PR #67 review in the
  requested work log.
- Status: Open. Independent review and CI will be pinned to the final PR head.
  Merge awaits the user's explicit approval.
- Live impact: None. Documentation only, with no restart required.
- Follow-ups: VERSION CONTROL records final review and CI in the PR description
  and presents the exact commit for the user's merge decision.

### 2026-12-04 22:49 ET — Codex's review of PR #67 requests changes (not yet verified)

- What: Codex (acting as reviewer) reviewed PR #67, branch
  `fix/qqq-trade-rows-blended-exit`, at
  `345a386a0baffef6fe4574b8a6c9215deff333d5`. Five findings are listed below.
  The team's CODE REVIEWER has **not yet verified** them; it will verify them on
  QQQ LIVE STRATEGY's new commit.
- Why: Partial fills, historical rows and reversible repair need consistent
  quantities, prices and returns before the change can be approved.
- Status: Open; Codex requested changes. CI passed with 1,215 backend tests and 52
  frontend tests, plus the frontend build. The focused local QQQ run passed
  82 tests using an isolated worktree, scratch database, blank credentials and
  no settings file. Codex reproduced the findings using synthetic data.
- Live impact: None from this review. Deployment of a corrected PR would require
  an approved restart. Historical repair requires its own user approval.
- Follow-ups: QQQ STRATEGY and BACKEND address the findings and add regression
  cases. QA verifies them and updates the catalog. CODE REVIEWER verifies the five
  findings and reviews the new exact commit before a merge is proposed.

#### Codex's review findings at `345a386` (not yet verified by CODE REVIEWER)

1. **Major — split-row quantity inflation.** `store.py:124` infers the row's
   original quantity from the whole session whenever a partial close has booked
   P&L. In a 49+2 split under a 51-contract session, partially closing the
   two-contract row and then finishing it changes that row to 51 contracts.
   A synthetic short with a $2.00 entry and $1.00/$0.50 exits produced 51 at
   $1.951, while its fills support two at $0.75. Preserve the quantity attributable
   to each row and test a split row with multiple closes.
2. **Major — legacy return calculation.** `store.py:134` divides lifetime P&L
   by the final tranche's cost when `entry_quantity` is absent. The existing
   51-to-2 fixture produces a 2,166.79% return after the change. Its prior
   final-tranche return was 69.37%. Preserve the fallback or report the return
   as unknown when the full cost basis cannot be established.
3. **Major — unknown exit converted into a price.**
   `repair_qqq_trade_rows.py:84` accepts a partially priced row subsequently
   closed through `close_leg_trades_unpriced`. Its accumulated P&L covers only
   earlier fills. The repair invents a blended exit for the unknown final fill.
   Skip NULL exits and retain zero as a valid settlement price.
4. **Major — historical split records overcounted.**
   `repair_qqq_trade_rows.py:92` checks that aggregate quantity is below the
   session size, then restores the target row to the entire session size. In a
   synthetic 51-contract session with another five-contract row per leg, the
   repaired totals become 56 per leg. Require evidence of the target row's
   original quantity or skip ambiguous split records.
5. **Major — incomplete repair and rollback guards.**
   `repair_qqq_trade_rows.py:123` omits `return_pct`, `entry_price` and strategy
   identity from its expected-state check. A synthetic rollback silently erased
   an intervening return correction. Guard the full relevant state and verify
   that a mismatch rolls back every row in the transaction.

Codex's review also identified a pre-existing limitation for QQQ STRATEGY to assess.
Successive broker-liquidation sweeps supply cumulative average fill prices, which
the runner applies to each newly closed quantity. A derived journal exit can
therefore differ from the actual fill-weighted exit. Add a two-sweep regression
before claiming that all such prices are fully reconciled.

### 2026-12-04 17:40 ET — Codex project-manager handoff

- What: VERSION CONTROL fetched `origin/main` at `193402b` and created
  `codex/pm-handoff-2026-12-04` in an isolated worktree, then fast-forward pulled
  that checkout. ARCHITECT and QA read the architecture, ADRs and test catalog.
- Why: The shared development checkout has existing edits and is on a divergent
  work-in-progress branch. The isolated checkout provides the current main base
  for the requested README handoff.
- Status: Main and PR #67 CI verified green. TRADING MONITOR observed HTTP 200,
  `trader=true` and `settings_writable=true` at 17:40 ET and again at 22:48 ET.
- Live impact: None. The session checks used GET requests and log reads.
- Follow-ups: ARCHITECT confirms the XSP implementation lives in
  `backend/app/strategies/iron_fly/`, then shared with archived SPY (SPY was removed
  on 2026-12-09, ADR-0013). PM carries forward
  the pending decisions and held work listed in Current state.

## Architecture

```
backend/   FastAPI + async SQLAlchemy + httpx (Alpaca) + tastytrade SDK (data)
  app/
    config.py            env-driven settings (APCA_* Alpaca keys, Tastytrade OAuth creds)
    auth/                connection-state auth (authenticated == Tastytrade OAuth probe verifies)
    broker/              Alpaca paper orders (paper lock, tsys- tag), app-owned ledger, account
    engine/              kill-switch task registry, per-strategy workers, execution, recovery
    strategies/          BaseStrategy + registry: qqq_credit_spread and iron_fly (XSP);
                         strategy_2–4 are Coming Soon placeholders
    backtest/            pure-Python metrics + historical runner
    services/            market status/overview, logging + journal/calendar
    routers/             dashboard, strategies, journal, websocket
    db/                  models + async engine (SQLite dev / Postgres prod)
  tests/                 kill switch, journal, strategy gating, worker, backtest
frontend/  React + Vite + Recharts — the operator console (see "Frontend" below)
  src/
    App.jsx              shell: navigation rail, toolbar, emergency stop, banners
    components/          Dashboard, StrategiesTab/StrategyDetail,
                         CalendarTab (journal), ApiTab (connections), shared widgets
    operator.css         operator console design system (layout, panels, tables, charts)
    redesign/            standalone sample-data concept preview (never calls the API)
docker-compose.yml       postgres + backend (serves the built UI) + refresher + caddy
```

## Frontend: operator console

![Overview: market board (XSP first), account figures and the QQQ and XSP strategy cards](docs/images/dashboard.png)

<sub>The live app (7f1b15a) on 2026-12-09 after the close, Alpaca paper account. The sidebar
account card is hidden. Figures are paper P&L.</sub>

The UI is dark throughout: a navigation rail and a workspace. A persistent toolbar shows feed
status, the order mode (Alpaca paper) and the **Emergency stop**. A footer shows the data,
broker and order sources. Connection banners appear above every screen. Broker
reconciliation issues are recorded in the journal, and each strategy manages its own entry checks.

| Screen | What it shows |
| --- | --- |
| **Overview** | Market board, Alpaca paper account metrics, app-owned positions, strategy activity, allocation budgets, system health |
| **Chart** | New charts fill the workspace with price and volume. **Indicators** adds studies, and **Watchlist** and **Positions** open the optional panels. Intraday charts show available saved candles while full history loads and live trades update the current candle. **Saved 1m** opens archived one-minute prices and volume for the selected symbol and session date. |
| **Strategies** | Strategy table plus detail, allocation, activation and backtest workflows |
| **Allocation** | Split of the live Alpaca account equity between XSP and QQQ, with today's frozen fund and position |
| **Journal** | Month calendar of sessions with per-day session detail |
| **Connections** | Tastytrade market data, Alpaca paper, and order-routing settings |

![Journal: December 2026 calendar with each session's P&L and trade count](docs/images/journal.png)

### One-minute market archive

After each regular equity close, the backend saves Tastytrade one-minute open, high, low,
close, and volume to the application database. It collects the provider's minutes from
04:00 through 20:00 Eastern, including pre-market and after-hours trading. Minutes with
no reported candle stay empty. The background job runs with the browser closed, checks
every five minutes, and reconciles the entire session on its first pass after 20:20 Eastern.
After a restart it resumes from the last completed session for each symbol.

The default symbols are SPY, QQQ, DIA, IWM, VIXY, NVDA, AAPL, TSLA, MSFT, and AMZN.
Set the comma-separated `MARKET_ARCHIVE_SYMBOLS` in `backend/.env` to change them.
An empty value disables recurring saves. A newly added symbol starts with the most
recent regular session that has closed. Saved sessions remain available through
`GET /api/market/minutes?symbol=SPY&day=YYYY-MM-DD`. Omit `day` for the latest saved session.

Notes:

- **Real data only.** The main app shows no sample figures or mock charts. Missing account
  values show as dashes, and stale snapshots are labelled. Allocation bars are strategy
  budgets, not measured risk.
- **The UI is not the safety layer.** Order routing, activation, resume and emergency stop
  keep their confirmation dialogs, and the backend still enforces every check.
- **Responsive:** each main screen works at 390px width without horizontal scrolling.

### Concept preview (sample data)

`frontend/redesign.html` is a standalone, sample-data version of the original design. It runs on
browser-local state, resets on reload and never calls the broker or app APIs. Its screenshots
in `frontend/redesign-preview/` show the earlier light-workspace concept, not the live app.

```bash
cd frontend
npm run dev -- --host 127.0.0.1 --port 5174   # open http://127.0.0.1:5174/redesign.html
npx vite build --config redesign.config.js    # builds to frontend/dist-redesign
```

## Key guarantees

- **Broker readiness.** The Tastytrade OAuth probe determines whether the live data feed
  is available. The local app opens without a login. Hosted deployments use Caddy Basic
  Auth and TLS for access to the dashboard and API.
- **"Coming Soon" is enforced server-side** — activation, capital allocation, and backtest are
  rejected with `409` for not-ready strategies. The UI hiding is cosmetic only.
- **Orders go to Alpaca paper only** — `ENABLE_LIVE_ORDERS` ON (default) = tagged orders to
  `https://paper-api.alpaca.markets`; OFF = simulated fills, no order sent. Even when ON,
  every write is refused unless both Alpaca paper keys are set and `APCA_API_BASE_URL` is
  the paper host. Live (real-money) Alpaca is locked in code. No code path sends orders to
  Tastytrade.
- **Kill switch is real** — cancels every tracked async worker (even if flatten throws), is
  idempotent, and reports partial failure (`fully_flat`). Flatten cancels and closes only
  the app's own (`tsys-`) orders and quantities on the shared Alpaca account.

## Run locally (no Docker)

Backend (boots with zero infra — SQLite). Put the Alpaca paper keys in `backend/.env`
(`APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`; `APCA_API_BASE_URL` defaults to
`https://paper-api.alpaca.markets`) for orders, and the Tastytrade OAuth provider secret +
refresh token for market data; the API tab shows both connections:

```bash
cd backend
../.venv/bin/pip install -r requirements.txt
../.venv/bin/python -m uvicorn app.main:app --port 8000
```

Frontend:

```bash
cd frontend
npm install
npm run dev   # operator console at http://localhost:5173  (talks to backend on :8000)
npm run build # production build to frontend/dist (served by run_web.sh and Docker)
```

## Run as a web app (browser)

One command builds the React UI and serves it together with the API from a single
uvicorn process, then opens it in your browser — no native window, no separate dev server:

```bash
./scripts/run_web.sh          # serves http://127.0.0.1:8765 and opens it
```

It binds to `127.0.0.1` (local machine only). For LAN access change `--host` to `0.0.0.0`
in the script —
**local network only; do not expose to the internet without adding real auth + TLS** (see
`docs/superpowers/specs/2026-06-26-web-app-migration-design.md`).

## Run as a background service (macOS LaunchAgent)

`com.tradingsystem.web` runs the same server as `run_web.sh` (API + built UI on
`http://127.0.0.1:8765`) at login, and restarts it if it exits:

```bash
./scripts/install_autostart.sh     # write + load ~/Library/LaunchAgents/com.tradingsystem.web.plist
./scripts/uninstall_autostart.sh   # stop + remove it
launchctl kickstart -k gui/$(id -u)/com.tradingsystem.web   # restart after code changes
```

To open it from a phone or another device on the same Wi-Fi, install it in LAN mode and
browse to the Mac's address (e.g. `http://<mac>.local:8765`):

```bash
RUN_WEB_HOST=0.0.0.0 ./scripts/install_autostart.sh
```

LAN mode uses plain HTTP. Anyone who can reach the server can view account data, change
order routing, activate strategies, and use the emergency stop. Use LAN mode only on a
trusted network. Use the Docker stack below for remote access. To switch back to this
Mac only, run `RUN_WEB_HOST=127.0.0.1 ./scripts/install_autostart.sh`.
The server only answers to an IP address, `localhost`, a `.local` name or a name listed
in `ALLOWED_HOSTS` (backend/.env), so a web page cannot reach it through DNS rebinding.
If you open it by another name (a router `.lan` name, a Tailscale name), add that name.

Logs go to `~/Library/Logs/trading-system.{out,err}.log`. The plist doesn't set
`ENABLE_LIVE_ORDERS`; order routing follows `backend/.env` (default ON = Alpaca paper when
keys are set). Re-run the install script
after moving the repo. Rebuild the UI (`cd frontend && npm run build`) before restarting so
the service serves your frontend changes.

## Fund allocation

XSP and QQQ size from a share of the live Alpaca account equity. Set the
percentages on the **Allocation** tab (each 0-100, total 100%). Before the first save the
default is an even split that totals exactly 100% (50/50; with an odd count the last listed key
takes the cent remainder). A `spy_iron_fly` key is refused, and an old saved SPY row is ignored.
At 09:30 ET on each trading day the app freezes a snapshot of equity, each strategy's fund
(`equity x percent`) and its whole-unit position (XSP: 1 fly per $5,000; QQQ: 1 spread
per $1,000). The strategies size from that snapshot all day. Changes you save apply from the next
trading morning's snapshot, never to a snapshot already taken. If Alpaca equity can't be read,
no snapshot is written and the strategies skip with "fund snapshot unavailable" (each after
its own grace). XSP's max-loss, buying-power and daily-loss checks apply to the snapshot
position.

## Strategies

**QQQ First-Hour Credit Spread** (`qqq_credit_spread`) runs **in this app on the Alpaca
paper account**; Tastytrade supplies market data only. Code:
`backend/app/strategies/qqq_credit_spread/`. Its entry and close rules are a port of the
external runner (`~/live_system_maintenance/live`, `com.karan.spreadlive`), checked for
parity against that runner's own functions (`backend/tests/test_qqq_spread_logic.py`).
Unlike the runner it has **no ML model**: every spread is held to expiry (ADR-0022).

- **10:30 ET entry.** Reads the completed first hour (Tastytrade 1-minute candles): green
  sells a $1 put spread, red a call spread, flat skips.
  - **Pricing (ADR-0016, ADR-0017, ADR-0021):** once any signal wait has cleared, the first
    3 s window tries the natural + 1¢ (`QQQ_SPREAD_IMPROVE_CENTS`, 0 = off; only if that is
    strictly below the mid); after that
    the limit is the **live natural credit** (short bid − long ask), never below `QQQ_SPREAD_MIN_CREDIT` (0.02). There is no floor at the
    10:30 signal's natural (the user, 2026-12-15: "i don't want to skip any day"), so
    fills below it are accepted. At the signal the natural must be within $0.05 of the
    mid (a stub-quote guard): otherwise no order is sent and it re-reads every second
    until the book is clean, then enters; it never skips. On every later try a book
    that looks stubbed the same way never sets the price: the resting order is kept and
    the quotes re-read; it never skips. A missing quote
    at the signal also holds: re-checked every second until clean, never a skip. So do
    missing first-hour bars at 10:30 (re-fetched every 5 s) and a mid credit under 0.02:
    both wait, up to 15:00 (12:50 on a half day), instead of skipping. No first order goes out in the last 15 s
    before the deadline. A crash or service restart during the wait resumes it; a
    pause, stop or kill switch ends it and skips the day, with no order.
    Every second the app re-reads the quotes and the order, and replaces the order
    (cancel-confirmed, then a new tagged order) only when the limit moves by at least
    $0.01, at most every 3 s.
  - It keeps working until filled or **15:00 ET** (12:50 on a half day), at the size
    taken at 10:30, with no concession and no re-cut. The kept skips are a flat first hour
    or a strike that can't be placed, an unavailable or too-small fund snapshot, and an
    entry guard (Pause, the kill switch, invalid settings, a routing block). A runner that
    first starts after 10:40 is marked missed; a saved wait resumed after a restart is
    exempt.
  - At 10:29 the app primes the strikes' quotes and reads the two legs in parallel (#109).
- **Held to expiry (ADR-0022; #161, #162, #163).** By default QQQ never sends a close order:
  every spread is held through the 16:00 expiry. The setting `QQQ_SPREAD_HOLD_TO_EXPIRY`
  (default `true`) set to `false` restores the old 15:50 mid close and 15:55 last resort; it
  needs a restart, and restarts are barred 09:30–16:00 ET, so there is no same-day revert.
  That old close path is hardened by ADR-0022's PR B1 (#188;
  `docs/qqq-close-hardening-table.md`). Close orders are tracked until resolved, so a
  second close is never sent beside an unknown one, and a lost close is booked at its own
  fill. After a kill, `after_kill_reconcile` checks the day.
  - **Known gaps: multi-contract partial closes** (the user, 12-23: "merge now, fix
    later"). These apply only when the app sends a QQQ close, that is, with
    `QQQ_SPREAD_HOLD_TO_EXPIRY=false`:
    - (a) a close fill landing between the last poll and the 15:55 settle's ledger read is
      booked at the limit, not the fill. With qty ≥ 2 the rest can be held into expiry.
    - (b) a split fill across a re-priced pair is priced at the later order's cumulative
      average.
    - (c) a ledger lagging the fills can leave a ≥3-lot close's last contract at the
      cumulative average.

    The follow-up redesign (multi-lot closes booked from Alpaca's per-fill FILL activities) is required before the 15:50 close is turned back on (hold_to_expiry OFF) with qty > 1. Details are in `docs/qqq-close-hardening-table.md` "Known gaps"; the
    cases are pinned as strict xfail tests.
  - **Watch-only pass, 15:44–16:04** (12:44–13:04 on a half day). No orders. It books
    Alpaca's own near-close liquidation at Alpaca's prices, and keeps the 15:55 / 15:59
    pin-risk alerts. A failed read backs off quietly and alerts once after 3 minutes.
  - **Alpaca's 15:45 liquidation:** Alpaca closes near-the-money expiring spreads from about
    15:45 ET when the account can't carry the assignment. The user accepted this; most pin
    days are expected to end this way, booked the same day as a broker close.
  - **16:04 classification** (13:04 on a half day), from the **15:59 minute close**, when the
    app ledger and Alpaca both still hold the full spread. A missing bar is retried until
    16:10, then spot is a logged fallback; with no price at all the day is a pin ("moneyness
    unknown").
    Every kind becomes `expiry_pending` with a **provisional** P&L, marked provisional in the
    session P&L, Live P&L "Today", the Strategies totals, the calendar and the journal:
    - **both legs out of the money:** "Held to expiry — expires worthless": +credit, less
      the fees the morning booking charges;
    - **both legs in the money:** "— max loss": (credit − width) × qty × 100, less fees;
    - **a pin day** (the close between the strikes, or within `QQQ_SPREAD_PIN_BAND`, $0.15,
      of one): "— pin day": no figure; shares are expected overnight;
    - **Alpaca closed only the short:** "— short leg closed, long expires": a normal
      outcome, booked by the next morning's reconciler. If the remaining long is in the
      money at the close, the day is classified as a **pin** instead, with an alert that
      the long may be exercised into shares.

    If Alpaca has already dropped the contracts, any liquidation fills since 15:44 are
    booked as a late broker close; otherwise the day is held. A failed read at 16:04 is
    retried (for up to 2 hours), never turned into an error; only a real ledger/account
    mismatch alerts.
  - **The next morning** the expiry reconciler books Alpaca's actual outcome and marks the
    provisional figure confirmed or adjusted. Until 09:30 ET the next session day, legs
    already flat at Alpaca whose expiry activities haven't posted are "awaiting broker
    expiry booking": no false reconciliation alert.
  - **Delivered shares (a pin day Alpaca didn't liquidate):** the app never trades them
    itself. From 16:04 on a pin day, and while any delivered shares are open, a **red
    banner** shows on every screen ("shares may be delivered", then the open lot; it
    mentions they may reduce buying power and block XSP's entry). The morning delivery
    alert carries the same buying-power note and repeats each session morning, and QQQ's
    next entry still goes ahead with one alert. Booking a broker liquidation of the
    shares comes in a later PR (ADR-0022's PR C).
  - **Kill switch on a held day:**
    - between 15:44 and 16:00 it flattens the spread at market at once (the emergency
      button);
    - between 16:00 and 16:04 it sends nothing for the just-expired legs and reports
      "deferred: awaiting the 16:04 classification", then "held to expiry, left for the
      broker's expiry booking"; the legs stay open for the morning booking. Because the kill
      stops the QQQ worker, it schedules a **one-shot 16:04 classification**, so the pin
      alert, the banner and the provisional P&L still appear that evening;
    - with delivered shares open, it **closes the app's own lot at market** (sell if long,
      buy to cover if short; never other QQQ on the account; a regular-hours market DAY
      order, with no extended-hours trading) and books the sale; once settled the banner
      and alerts stop. Out of hours it sends no share order: it records a pending close and
      at 09:30:05 ET on the next trading session re-reads Alpaca's position, sending only
      what is still open (nothing if Alpaca has already liquidated). That removes the
      overlap with Alpaca's liquidation at the open; any later overlap is caught by a
      double-close alert. A partial fill alerts with the quantity left.
- **Sizing:** `floor(fund / $1,000)` spreads from the 09:30 fund snapshot, with no contract
  cap. If the snapshot is unavailable it retries until 10:40 (the 10-minute grace), then
  skips.
  `QQQ_SPREAD_MAX_CONTRACTS` no longer affects live sizing (only the no-fund fallback used by
  tests and replays).
- **Safety:** every order goes through the app's tagged, paper-locked Alpaca path, and every
  open/closed decision reads what the app's own tagged orders filled. The day's session row
  is written before any order, so a restart never enters twice. A restart during a signal
  wait resumes it; once an order has been sent, a restart cancels the resting order and
  trusts the broker. Pause or Stop ends a saved wait (no order); the kill switch also
  cancels any working order and flattens.
- **Activation is refused** while `ENABLE_LIVE_ORDERS` is off (it never runs on simulated
  fills), without Alpaca keys, or while `com.karan.spreadlive` runs with
  `--alpaca-paper`: that paper copy uses the same Alpaca paper account and closes by the
  positions Alpaca reports. (The daemon itself was stopped by the user on 2026-12-03; the
  check stays.)
- **Fees:** a same-day estimate of $0.04 per contract per fill is booked in each leg's P&L.
  Alpaca's real fees replace it in the views the next day (see "Fees" below).
- Sessions: `GET /api/strategies/qqq_credit_spread/sessions`. Settings: `QQQ_SPREAD_*` in
  `backend/app/config.py`, and the final-rule cadence in `qqq_credit_spread/params.py`.
- Open **Strategies → QQQ First-Hour Credit Spread → Backtest results** for the daily
  replay from February 1, 2024. It prices one spread with historical Alpaca minute bars,
  zero modeled bid–ask spread cost and estimated Alpaca option fees. The equity curve starts at
  $1,000 and adds each trade's net P&L. The CSV identifies modeled
  intrinsic exits, rule skips, missing entry data and unresolved exits.
- The trading system writes `backend/data_cache/qqq_credit_spread/daily_alpaca_zero_spread.csv`
  through the latest session whose exchange close was at least one hour ago. From `backend/`, run
  `../.venv/bin/python -m scripts.refresh_qqq_backtest` to update it. On the installed
  Mac, the one backtest-refresh job (`python3 scripts/install_backtest_refresh.py --install`,
  see "Daily backtest refresh job" below) publishes it one hour after each exchange close,
  including early closes, with catch-up at login or wake.

![QQQ strategy panel: fund, position, Risk card (no daily-loss limit), today's P&L and closed legs](docs/images/qqq-risk.png)

**XSP 0DTE Iron Fly** (`xsp_iron_fly`) is the live fly. XSP (Mini-SPX) options are
cash-settled, European and PM-settled, so there is **no assignment or share delivery**:
whatever is held at 4:00 pm settles to cash. Code: `backend/app/strategies/iron_fly/`
(`XspIronFlyStrategy`; XSP-only since ADR-0013).

- **Rules:** a 09:45 ET at-the-money iron fly with 10-point wings as one net-credit order,
  a 1.5× ask stop per short with the stub-quote guard, half days traded (ADR-0018: the
  entry cutoff is 12:30 on a 13:00 close, and a worker must start at least 60 min before
  the close), and
  `floor(fund / $5,000)` flies from the 09:30 fund snapshot, with the max-loss,
  buying-power and daily-loss checks. Settings: `XSP_FLY_*`.
- **09:45 waits never skip (ADR-0017).** A missing or stale quote or spot, a too-wide leg,
  a stub book, a failed chain lookup or an implausible credit at the signal is re-checked
  every second until clean or the entry cutoff; a wait still open at the cutoff ends the
  day with no order. Only an unreadable fund snapshot (after its grace) and permanent
  reasons skip: a halt, no 0DTE expiry or no listed strikes, too little time to the
  close, or sizing to 0. During the wait the strikes and size are re-picked from live data
  each second. A data or stub wait is saved as `waiting` before any order: a crash or
  restart resumes it, and Pause, Stop or the kill switch ends it with no order (both
  #139; a fund-only wait isn't saved, so a restart during it can end as missed).
- **Entry pricing (ADR-0016, ADR-0017, ADR-0021).** Once any signal wait has cleared, a 15 s
  walk starts at the natural + half the mid − natural gap and steps down to the natural
  (`XSP_FLY_ENTRY_WALK_FRACTION` 0.5, `XSP_FLY_ENTRY_WALK_SECONDS` 15; either 0 turns it
  off; a re-center restarts it). From then on the
  combo is sent at the **live natural credit** (the two short bids − the two long asks),
  with no floor at the signal's natural (the
  user, 2026-12-15), so a late fill can carry more max loss than the sizing assumed. At
  the signal the natural must be within $0.20 of the mid (a stub-quote guard,
  `entry_max_natural_gap`): otherwise no order is sent and it re-reads every second until
  the book is clean, then enters. On later tries the same check holds the same way. No
  day is skipped for price, quotes or data: a missing quote, a too-wide leg or a stale
  spot at 09:45 is re-checked every second until clean (no more 2-minute grace skip), and
  only no fill by the entry cutoff leaves the day unentered. While nothing has filled, the
  fly **re-centers** on the live spot when spot stays 1.0 pt or more from the body for 3 s
  (30 s cooldown; same quantity; ADR-0019). Every second the app re-reads the four
  quotes and the order; it cancels, confirms terminal and re-sends for the remainder
  only when the limit moves by at least $0.01, so only one combo is ever working. It
  keeps going until every sized fly fills or **15:00 ET** (12:30 on a half day), with no
  price concession, no 2-minute window and no re-cut: the quantity stays as sized when
  the first order is sent (during a 09:45 data or stub wait, strikes and size are
  re-picked from live data each second), and never more flies than sized fill (an over-fill halts). Every order is a
  complete iron fly; the quantity may fill across several of them (user, 2026-12-08).
  Flies that fill while the rest is still working are complete positions and are
  protected at once:
  - each filled short gets its stop level (1.5× its average entry) and an Alpaca
    stop-limit for the filled quantity right after the fill; a later fill re-sizes it
    (cancel-confirm, booking any racing fill, then placed again for the new quantity at
    the new level), so a stop always rests on what filled;
  - every second the entry loop also checks the filled flies. A short at or over its
    stop, the daily-loss limit on the filled flies, their quotes stale for 5 s, or a
    broker stop that filled ends the chase, and the filled flies go to the normal
    monitoring (the resting stops are adopted, never doubled).
  A stale, missing or
  wide leg quote never re-prices; the resting order keeps resting. A 429 backs off and
  keeps going; an ambiguous POST (5xx or timeout) is resolved by its client id before
  anything else is sent; an unknown order state halts. Once an order has been sent, a
  restart mid-entry cancels it and never re-enters. If the entry fills unpaired (legged path), the missing legs go at the fresh
  mid (5 tries, 1 s each), then at the takeable price for up to 60 s; still unpaired,
  the excess is unwound and the strategy halts with an alert. There is no drift guard
  by default (`entry_max_drift` is opt-in): the order follows the live natural wherever it
  moves, with the quantity fixed at the first order. At 09:44 the app looks
  up the chain and subscribes the spot plus the strikes around the expected body (body
  ±2, each wing ±2), so 09:45 finds live quotes; priming is best effort and changes no
  freshness check.
- **Broker-side stops** (`XSP_FLY_BROKER_STOPS`, on by default; details below).
  Right after the entry fills, each short gets an Alpaca `buy_to_close` **stop-limit** DAY
  order. It triggers $0.10 below the 1.5× stop (`XSP_FLY_BROKER_STOP_OFFSET`); its limit
  is the stop plus max($0.30, 10% of the stop). It is read back every 5 seconds, paused
  on a stubby quote near the trigger and re-placed after 3 healthy seconds, re-adopted
  on a restart, and cancelled (confirmed) before any app close, flatten or kill-switch
  close. A restart also places a stop for an open short that has none on record. An unknown
  placement never halts (see "XSP broker-stop details" below).
  - **XSP price steps:** both prices sit on XSP's tick, each rounded on its own step
    ($0.01 under $3.00, $0.05 from $3.00). The trigger rounds down, so on a nickel it
    can sit up to $0.15 below the stop. A nickel limit rounds down, never above the cap;
    a penny limit rounds up. Example: stop $3.39,
    trigger $3.25, limit $3.70 (cap $3.729). A price off the tick is never sent: it
    counts as a rejected stop.
  - **Take-over at the fresh mid, never a market order (user's final rule):** if the
    broker stop is rejected (at once or after Alpaca accepted it), cancelled or expires,
    or the stop is skipped or gapped past its limit, the app first cancels it (confirmed
    terminal, booking any fill that raced the cancel), then rests a buy-to-close at the
    **fresh mid**, rounded up to the cent (to the next nickel at or above $3.00). Every
    second it re-reads the quote and the order and re-sends only when the limit moves a
    tick, until filled, with **no price cap**. A quote that fails the stop's guards
    never re-prices. While it rests no broker stop is working; the log records how long
    each mid close ran (`seconds_unprotected`). The broker stop-limit itself is unchanged
    (trigger $0.10 below the stop, the capped limit above). Kill switch, daily-loss and
    pre-close flattens stay immediate and marketable.
- **End-of-day check:** after the close the app compares Alpaca's app-tagged fills with
  the day's own booked fills.
  - If Alpaca shows a fill the session never booked, the fly **halts before the next
    entry** until a human clears it. The halt reason names the order where it can.
    Nothing is closed automatically.
  - If Alpaca can't be read, even after retries, it only alerts ("couldn't verify the
    day's fills") and doesn't halt (#118).
- **Fees:** a same-day estimate of $0.61 per contract per fill (`XSP_FLY_FEES_PER_CONTRACT`),
  booked on each fill. Each leg's fees come from the fills it actually booked (#122).
  Alpaca's real fees replace the estimate in the views the next day.
- **Cash settlement:** surviving legs are held to the
  4:00 pm cash settlement and booked at intrinsic against the XSP settlement value, read
  60 seconds after the close and retried for an hour. If it is still unavailable, the
  session stays open and the next start books it. A long wing that nobody bids for during
  an entry unwind is booked at $0 and left to expire (defined risk) instead of halting.
  XSP prices trade in $0.01 below $3.00 and $0.05 from $3.00.
- `GET /api/strategies/xsp_iron_fly/sessions` returns its sessions and halt state;
  `POST /api/strategies/xsp_iron_fly/clear-halt` clears its own daily-loss flag
  (`xsp_fly_halt`).

**XSP broker-stop details.** While a broker stop-limit rests on a short:

  - The app reads it back every 5 seconds and books its fills at Alpaca's price.
  - **Stub-offer guard:** a stub can still trigger the order and close the leg early
    at the real price. So if the short's quote near the trigger turns stubby
    (one-sided, or wider than the stop guard allows), the app cancels the broker stop
    and its own guarded stop handles the leg. Once the quote has been healthy for 3
    seconds, the broker stop is placed again. A missing or stale quote doesn't pause
    it: when the app is blind, the broker stop is the protection.
  - **One closer at a time:** any app close of a short cancels its broker stop first,
    so the two never both close it. Pre-close and daily-loss flattens and the kill
    switch keep their limit orders.
  - **Restarts and halts:** a restart keeps the stops and books fills that landed while
    the app was down. A halt leaves them resting, except on the leg the halt involves.
  - **Unknown placement never halts:** if the stop POST's result is unknown (a 5xx or
    a transport error), the app's own stop keeps the leg. It alerts once per leg.
    - The stop is looked up by its client id: every 2 seconds for the first 10, then
      backing off to every 30 seconds. If Alpaca has it open, it is adopted; if it
      already filled, the fill is booked.
    - From 30 seconds after the unknown result, the app reads its open orders on that
      short. If there are none, a new stop is placed with a new client id. If there is
      exactly one, and it matches the stop (buy-to-close stop-limit, same quantity and
      prices), it is adopted by id. Anything else is never joined by a second stop, and
      two working orders on one short halt the fly.
    - Earlier unknown placements stay on watch until the leg closes. One that turns up
      open is cancelled (confirmed); a fill on it is booked, or the fly halts if it
      can't be.
    - **Before the app closes a short that has had a broker stop**, it cancels its
      working broker stop (confirmed), and only that order. The wider sweep runs in two
      cases: when the stop is still unresolved, or when earlier unknown placements are
      still unsettled. That sweep cancels (confirmed) every other app order resting on
      the short and books any fill on them; the old-placement sweep also runs when the
      broker stop's own fill closes the leg. The app then checks Alpaca's actual
      position in the contract. If the short is already
      smaller than the session expects (for example a hidden stop filled first), it
      never sends the close. It books the missing fill from the app's orders on that
      contract, or halts if they don't account for it.
    - If the orders or the position can't be read, nothing is sent that tick: the leg
      stays "stopping" and is retried, with one alert. Only a cancel that can't be
      confirmed halts.
    - A halt leaves another short's unresolved stop in place.
    - A restart adopts an unresolved stop that Alpaca has open (so it is kept, not
      swept). After the restart sweep, a stop that was never adopted is placed again,
      including one the sweep itself cancelled.
    - Not fully covered: an order Alpaca shows neither by client id nor in any listing
      for 30 seconds or more. The position check before the app's first close attempt
      catches a fill that landed before it, but not one that lands after that check.
- **XSP full backtest, kept current daily** (`scripts/refresh_xsp_backtest.py`). Each trading
  day, 75 minutes after the close (after the XSP fly's settlement read), it adds the session to
  `backend/data_cache/xsp_full_bt/` and republishes `summary.json` (schema 1),
  `xsp_full_backtest_days.csv`, `xsp_full_backtest_trades.json` and `report.md` atomically.
  XSP 5-minute bars and the SPX daily close (settlement = SPX close / 10) come from the running
  app's `GET /api/market/bars` (Tastytrade, about six trading days back); option bars from
  Alpaca. A day with missing or incomplete bars is skipped and logged, never filled in, and
  later days wait for it. `--dry-run` shows what would be added without writing. The spot
  store (`spot_5m.csv`) is seeded once from the IBKR export via `XSP_5M_CSV=<file>`. On a
  session day no work happens from 60 minutes before the open (08:30) until close + 75 min (the entry,
  market hours, the fly's settlement read); an incomplete day exits 0 with a warning and the
  next 06:15 run retries; a failed rebuild is republished by the next run. It runs in the one
  backtest-refresh job below.
- **Daily backtest refresh job (QQQ, XSP).** One job refreshes both strategies'
  backtests: `deploy/backtest-refresher.sh`, the same loop on the Mac (LaunchAgent
  `com.tradingsystem.backtest-refresh`) and on a VPS (the docker compose `refresher`
  service). Each strategy runs in its own loop at login (or container start) and daily at
  06:15 ET, with its own timing rules and lock: QQQ publishes at close + 60 min, XSP at
  close + 75 min outside its 08:30 → close + 75 quiet window. A failed run retries every
  30 minutes without blocking the others. A Mac that slept through 06:15 catches up within
  5 minutes of waking. Output, prefixed per strategy, goes to
  `~/Library/Logs/com.tradingsystem.backtest-refresh.log`. Install on the Mac (outside market
  hours) with `python3 scripts/install_backtest_refresh.py` (prints the job) and then `--install`:
  it unloads the old `com.tradingsystem.{qqq,spy,xsp}-backtest-refresh` jobs (SPY included) and moves them to
  `~/Library/Application Support/TradingSystem/retired-launchagents/`. The job runs from the
  live checkout: each refresh picks up new code at its next run, while the loop itself changes
  only when the job is reinstalled.

![XSP strategy panel: fund, 11 flies, Risk card (daily-loss limit −$1,000 × flies), today's P&L and closed legs](docs/images/xsp-risk.png)

**SPY 0DTE Iron Fly: removed** (ADR-0013, 2026-12-09, the user's decision). The strategy,
its code, its backtests and its daily refresh are gone from the app.
- **Past SPY days stay visible** in the journal and calendar (the user: "Keep them
  visible"), from the kept trade rows. Nothing was deleted from the database.
- The ledger still retires past SPY legs and delivered shares through the read-only
  `backend/app/broker/legacy_spy.py`. Alpaca's order history keeps SPY's tagged fills
  forever, and without it they would reappear as live positions.
- SPY as a market symbol (charts, market overview, the minute archive) is unchanged.

## Fees (ADR-0012)

- **Same day:** each strategy books an estimate per option contract per fill: XSP $0.61,
  QQQ $0.04.
- **Next day:** the fee reconciler (`services/fee_reconciler.py`) reads Alpaca's FEE
  activities, read-only. It runs at startup and then on a schedule outside market hours.
  It writes the real totals into `strategy_fee_actuals`, one row per strategy per day. The
  strategies' own session rows are never rewritten.
  - Alpaca's fee rows don't name orders, so each fee type is split exactly over that day's
    app fills. ICF and EPI go to XSP only; OCC and ORF by contracts; TAF by contracts
    sold; REG by sale proceeds; CAT by trades.
  - Fills from other tools on the shared account stay unattributed.
- **In the views:** the profit views show `realized + (estimated − actual)` with an
  estimated/actual flag, so a day's P&L can change slightly the next morning.
- **Backtests:** the XSP backtest stays at its measured 1-fly rate ($0.55); the QQQ
  backtest adds the FINRA TAF Alpaca charges (#100).

## Risk

- **Risk card:** each XSP and QQQ panel on the Strategies page shows one (#114, #115). It
  shows the halt state with its reason, the daily-loss limit and how much of it today's
  realized loss has used (XSP: −$1,000 × flies; QQQ has none), realized today, the fund
  the strategy sizes from, today's max loss and the open legs or spreads.
- **API:** `GET /api/strategies/{key}/risk` returns each strategy's own risk state
  (`source: "strategy"`).
- **Open P&L with an unquoted leg (#143):** a leg with no quote uses its last valid mark
  this session; failing that a long is valued at $0, and a short at $0 only when far out of
  the money (1% of spot beyond its strike). Such totals are marked approximate. A short
  near or in the money with no mark stays unknown, so the total isn't understated.
- **The real gates** stay in the strategies:
  - XSP's halt flag and per-fly daily-loss limit;
  - the end-of-day unbooked-fill halt;
  - QQQ's spread-width cap (its loss is bounded by the $1 width when held to expiry).

## Order flow and speed (ADR-0014)

- **One keep-alive Alpaca HTTP client** (#112): about 60 ms per call instead of about
  250 ms. It still checks the paper lock and reads the keys on every request. A write that
  may have been sent is resolved by its client id, never resent.
- **XSP entry combos skip the per-try ledger scan** (#111). They state
  `position_intent="open"`, behind a positions-read guard.
- **Order history has no cap** (#101). The ledger keeps an incremental cache of the app's
  whole order history.
- **The `trade_updates` listener is on in shadow mode** (#113, `TRADE_STREAM_SHADOW=true`).
  - It **only logs**: no strategy uses it yet.
  - It runs only in the trading process, and keeps only the app's own events plus
    Alpaca's broker-origin events on contracts the app holds. Those held contracts are
    read from the ledger at every connect and reconnect, and every 60 s (#121).
  - `GET /api/orders/latency` shows its status and per-order timings.
  - Next steps (QQQ, then XSP, waiting on events) come after the shadow data is reviewed.
- **Parked, not built:** Alpaca's order replace (PATCH) for XSP entry resends (ADR-0015).
  The user parked it on 2026-12-10, since natural-price entries should rarely resend.
  Every resend stays cancel, confirm, resend.
- **Top-of-book size is logged** (log only). QQQ keeps each try's leg quotes with
  `bid_size` and `ask_size`, and `GET /api/orders/latency` lists as `depth_short` the legs
  whose displayed size was below the order quantity. XSP writes one "entry try" journal
  line per order with every leg's bid, ask and sizes.
  **Alpaca paper ignores displayed size:** a natural-price (marketable) entry fills its
  full quantity at once on paper. A real account at 50+ QQQ spreads or 10+ XSP flies
  could fill only part at the touch, so paper fill speed is an upper bound (ADR-0016).

## Operations

- **Restarts:** only SYSTEM MAINTAINENCE restarts the live service, after hours (outside
  09:30–17:05 ET) and with the user's approval, unless the user overrides. After a
  restart, `/health` must show `trader: true` and `settings_writable: true`.
- **Backtest refresh:** one job (`com.tradingsystem.backtest-refresh`, installed with
  `scripts/install_backtest_refresh.py`) publishes QQQ at about 17:00 ET (close + 60 min)
  and XSP at about 17:15 ET (close + 75 min) on regular days.
- **The live service on this Mac:** `com.tradingsystem.web` runs an installed copy of
  `scripts/run_live.sh` (`~/Library/Application Support/TradingSystem/run_live.sh`, put
  there by `scripts/install_autostart.sh`). It serves the latest `origin/main` from its own
  worktree, on the repo checkout's SQLite database (`backend/trading.db`), in LAN mode on
  :8765 (`RUN_WEB_HOST=0.0.0.0`). The Host guard is always on: IP addresses, `localhost`
  and `.local` names always pass, and `ALLOWED_HOSTS` adds names. The backtest refresh is
  the other trading LaunchAgent.
- **Tests:** a full suite may run when needed, even in market hours (the user,
  2026-12-15), but under `nice -n 19` and only one at a time across all sessions.
- **Hosted stack:** the Docker `refresher` and the cloud guide exist. A plan to run the
  live trader as the Docker stack on this Mac, then in the cloud, is a **draft only**
  (ADR-0020, PR #146), waiting on the user's decisions; nothing has changed.

## Run the full stack (Docker, hosted)

For a public deployment, follow the [step-by-step DigitalOcean guide](docs/cloud-deployment.md).

Postgres + FastAPI (serves the UI same-origin) + Caddy (TLS + Basic Auth). One image
builds the React UI and serves it with the API — no separate frontend container.

Docker uses the two (git-ignored) `.env` files directly — there are no example templates:

- **`./.env`** (repo root) — stack settings read by `docker-compose.yml`:
  `SITE_ADDRESS` (e.g. `localhost`), `BASIC_AUTH_USER`, `BASIC_AUTH_HASH`
  (`docker run --rm caddy:2-alpine caddy hash-password --plaintext '<password>'`),
  `APP_SECRET_KEY`, and optionally `POSTGRES_PASSWORD` (defaults to `trading`).
- **`backend/.env`** — app settings: Alpaca paper keys (`APCA_API_KEY_ID`,
  `APCA_API_SECRET_KEY`), Tastytrade creds (`TT_PROVIDER_SECRET`, `TT_REFRESH_TOKEN`,
  `TT_ACCOUNT_NUMBER`), and `ENABLE_LIVE_ORDERS`. It is mounted into the
  backend container (`/app/.env`) read-write, so settings saved from the API tab persist.
  It must exist before `docker compose up` (otherwise Docker creates a directory there).

```bash
docker compose up --build
# open https://localhost          (self-signed cert by default; accept it)
```

The API tab shows the Tastytrade (data) and Alpaca paper (orders) connections once the
stack is up — no separate gateway process to run.

**Hosted access.** Caddy requires Basic Auth over TLS for dashboard and API requests.
The backend port stays inside the Docker network so remote traffic goes through Caddy.
Set a strong `BASIC_AUTH_HASH` (`caddy hash-password`) and a real `APP_SECRET_KEY`. See
`docs/superpowers/specs/2026-06-26-web-app-migration-design.md`.

## Tests

Run tests only from a git worktree with its own `backend/.env` copy, or none. A full suite
runs under `nice -n 19`, one at a time across all sessions.

```bash
cd backend
../.venv/bin/python -m tests.test_kill_switch
../.venv/bin/python -m tests.test_backtest
DATABASE_URL=sqlite+aiosqlite:///./_t.db ../.venv/bin/python -m tests.test_journal
DATABASE_URL=sqlite+aiosqlite:///./_t.db ../.venv/bin/python -m tests.test_engine_worker
```

Frontend:

```bash
cd frontend
node --test $(find src -name '*.test.mjs')
```

## Adding real strategy logic

Implement a `BaseStrategy` subclass with `ready = True`, the overview metadata, and `scan()`
returning ranked `Candidate`s; swap it into `backend/app/strategies/registry.py`. The engine,
API gating, and backtest pick it up automatically.
