# Multi-Strategy Automated Trading System (Alpaca paper orders, Tastytrade data)

Runs trading strategies with **orders routed to an Alpaca paper account** (paper-locked in
code; live Alpaca is a deliberate future code change) and **Tastytrade for market data
only** (quotes, option chains, history; OAuth personal grant). The Alpaca paper account
may be shared with other tools: the app only touches orders it tagged (`tsys-`
client_order_id). Includes a live engine, dashboard, journal and equity backtests.
The Strategies tab lists the QQQ first-hour credit spread and the XSP 0DTE iron fly (the live
fly, cash-settled); the SPY 0DTE iron fly is archived (history only). Runs as a local web app, a macOS
LaunchAgent service, or a hosted Docker stack.

## Team work log (Codex)

### Current state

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
  `backend/app/strategies/iron_fly/`, shared with archived SPY. PM carries forward
  the pending decisions and held work listed in Current state.

## Architecture

```
backend/   FastAPI + async SQLAlchemy + httpx (Alpaca) + tastytrade SDK (data)
  app/
    config.py            env-driven settings (APCA_* Alpaca keys, Tastytrade OAuth creds)
    auth/                connection-state auth (authenticated == Tastytrade OAuth probe verifies)
    broker/              Alpaca paper orders (paper lock, tsys- tag), app-owned ledger, account
    engine/              kill-switch task registry, per-strategy workers, execution, recovery
    strategies/          BaseStrategy + registry (QQQ credit spread listed, switched off;
                         other slots Coming Soon)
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
docker-compose.yml       postgres + backend (serves the built UI) + caddy
```

## Frontend: operator console

![Operator console overview (concept preview with sample data)](frontend/redesign-preview/overview.jpg)

<sub>Screenshot of the concept preview (`redesign.html`, sample data). The real app uses the
same layout, filled with live data from the API.</sub>

The UI is a dark navigation rail with a light workspace. A persistent toolbar shows feed
status, paper/simulated order mode, the data and broker sources, and the **Emergency
stop**. Connection banners appear above every screen. Broker reconciliation issues are
recorded in the journal, and each strategy manages its own entry checks.

| Screen | What it shows |
| --- | --- |
| **Overview** | Market board, Alpaca paper account metrics, app-owned positions, strategy activity, allocation budgets, system health |
| **Chart** | New charts fill the workspace with price and volume. **Indicators** adds studies, and **Watchlist** and **Positions** open the optional panels. Intraday charts show available saved candles while full history loads and live trades update the current candle. **Saved 1m** opens archived one-minute prices and volume for the selected symbol and session date. |
| **Strategies** | Strategy table plus detail, allocation, activation and backtest workflows |
| **Allocation** | Split of the live Alpaca account equity between XSP and QQQ, with today's frozen fund and position |
| **Journal** | Month calendar of sessions with per-day session detail |
| **Connections** | Tastytrade market data, Alpaca paper, and order-routing settings |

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

`frontend/redesign.html` is a standalone, sample-data version of the design. It runs on
browser-local state, resets on reload and never calls the broker or app APIs. Screenshots
of all five screens are in `frontend/redesign-preview/`.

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

XSP and QQQ size from a share of the live Alpaca account equity (the archived SPY fly takes
no share and the Allocation tab doesn't list it; a `spy_iron_fly` key is refused). Set the
percentages on the **Allocation** tab (each 0-100, total 100%). Before the first save the
default is an even split that totals exactly 100% (50/50; with an odd count the last listed key
takes the cent remainder). A table saved before the switch (SPY and QQQ) ignores the SPY row:
QQQ keeps its percentage and XSP gets 0% (0 flies), so it totals less than 100% until you save
XSP's share.
At 09:30 ET on each trading day the app freezes a snapshot of equity, each strategy's fund
(`equity x percent`) and its whole-unit position (XSP: 1 fly per $5,000; QQQ: 1 spread
per $1,000). The strategies size from that snapshot all day. Changes you save apply from the next
trading morning's snapshot, never to a snapshot already taken. If Alpaca equity can't be read,
no snapshot is written and the strategies skip with "fund snapshot unavailable". Both flies still
apply their max-loss, buying-power and daily-loss checks to the snapshot position.

## Strategies

**QQQ First-Hour Credit Spread** (`qqq_credit_spread`) runs **in this app on the Alpaca
paper account**; Tastytrade supplies market data only. Code:
`backend/app/strategies/qqq_credit_spread/`. Its entry and close rules are a port of the
external runner (`~/live_system_maintenance/live`, `com.karan.spreadlive`), checked for
parity against that runner's own functions (`backend/tests/test_qqq_spread_logic.py`).
Unlike the runner it has **no ML model**: every spread is held to the 15:50 flat exit.

- **10:30 ET entry.** Reads the completed first hour (Tastytrade 1-minute candles): green
  sells a $1 put spread, red a call spread, flat skips. The limit credit is the live option
  mid, re-priced every 15 s (cancel-confirmed, then a fresh tagged order); unfilled at
  10:40 it is cancelled.
- **15:50 flat exit.** No model, stop or target: the whole spread closes at 15:50, walking
  the limit from mid to marketable, aiming to be flat by 15:55 (half days: 12:50 / 12:55).
- **Sizing:** `floor(fund / $1,000)` spreads from the 09:30 fund snapshot, with no contract
  cap. If the snapshot is unavailable it retries within the 10-minute entry window, then skips.
  `QQQ_SPREAD_MAX_CONTRACTS` no longer affects live sizing (only the no-fund fallback used by
  tests and replays).
- **Safety:** every order goes through the app's tagged, paper-locked Alpaca path, and every
  open/closed decision reads what the app's own tagged orders filled. The day's session row
  is written before any order, so a restart never enters twice; a restart mid-entry cancels
  the resting order and trusts the broker. Stopping the worker cancels its working order.
- **Activation is refused** while `ENABLE_LIVE_ORDERS` is off (it never runs on simulated
  fills), without Alpaca keys, or while `com.karan.spreadlive` runs with
  `--alpaca-paper`: that paper copy uses the same Alpaca paper account and closes by the
  positions Alpaca reports. The daemon may keep trading real money on Tastytrade.
- Sessions: `GET /api/strategies/qqq_credit_spread/sessions`. Settings: `QQQ_SPREAD_*` in
  `backend/app/config.py` (grace, re-price cadence, close times, sizing).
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

**XSP 0DTE Iron Fly** (`xsp_iron_fly`) is the live fly. XSP (Mini-SPX) options are
cash-settled, European and PM-settled, so there is **no assignment or share delivery**:
whatever is held at 4:00 pm settles to cash. Code: `backend/app/strategies/iron_fly/`
(shared with SPY; `XspIronFlyStrategy`).

- Same rules as the SPY fly below: 09:45 ET at-the-money iron fly with 10-point wings as one
  net-credit limit order, a 1.5× ask stop per short with the stub-quote guard, the same
  half-day skip, and `floor(fund / $5,000)` flies from the 09:30 fund snapshot with the
  max-loss, buying-power and daily-loss checks. It reads the same `XSP_FLY_*` settings.
- **Entry pricing (user's final rule, ADR-0010/0011).** The combo rests at the **exact
  fresh mid credit**, rounded up to the cent. Every second the app re-reads the four
  quotes and the order; it cancels, confirms terminal and re-sends for the remainder
  only when the limit moves by at least $0.01, so only one combo is ever working. It
  keeps going until every sized fly fills or **15:00 ET** (`entry_fill_cutoff`), with no
  price concession, no 2-minute window and no re-cut: the quantity stays as sized at
  09:45, and never more flies than sized fill (an over-fill halts). Every order is a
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
  anything else is sent; an unknown order state halts. A restart mid-window never
  re-enters. If the entry fills unpaired (legged path), the missing legs go at the fresh
  mid (5 tries, 1 s each), then at the takeable price for up to 60 s; still unpaired,
  the excess is unwound and the strategy halts with an alert. There is no drift guard
  by default (`entry_max_drift` is opt-in): the order follows the live mid wherever it
  moves, while sizing and max loss stay as fixed at the signal. At 09:44 the app looks
  up the chain and subscribes the spot plus the strikes around the expected body (body
  ±2, each wing ±2), so 09:45 finds live quotes; priming is best effort and changes no
  freshness check.
- **Broker-side stops** (`XSP_FLY_BROKER_STOPS`, on by default; works like SPY's below).
  Right after the entry fills, each short gets an Alpaca `buy_to_close` **stop-limit** DAY
  order. It triggers $0.10 below the 1.5× stop (`XSP_FLY_BROKER_STOP_OFFSET`); its limit
  is the stop plus max($0.30, 10% of the stop). It is read back every 5 seconds, paused
  on a stubby quote near the trigger and re-placed after 3 healthy seconds, re-adopted
  on a restart, and cancelled (confirmed) before any app close, flatten or kill-switch
  close. A restart also places a stop for an open short that has none on record (this
  restart step is shared code, so it also applies to the archived SPY fly). An unknown
  placement never halts XSP: see "Unknown placement never halts" under SPY below, which
  XSP follows exactly.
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
    pre-close flattens stay immediate and marketable. `XSP_FLY_STOP_CLOSE_MARKET` has no
    effect on XSP.
- Other differences from SPY: surviving legs are held to the
  4:00 pm cash settlement and booked at intrinsic against the XSP settlement value, read
  60 seconds after the close and retried for an hour. If it is still unavailable, the
  session stays open and the next start books it. A long wing that nobody bids for during
  an entry unwind is booked at $0 and left to expire (defined risk) instead of halting.
  XSP prices trade in $0.01 below $3.00 and $0.05 from $3.00.
- `GET /api/strategies/xsp_iron_fly/sessions` returns its sessions and halt state;
  `POST /api/strategies/xsp_iron_fly/clear-halt` clears its own daily-loss flag
  (`xsp_fly_halt`, separate from SPY's).
- **Handover from SPY to XSP** (automatic on the restart after this update):
  1. SPY is archived. On boot an active, scanning, paused or exiting SPY becomes `exiting`
     and only finishes its unfinished sessions (broker-confirmed expiry, delivered shares),
     then `stopped`; with nothing open it goes straight to `stopped`. It can't be started.
  2. On the **Allocation** tab, give XSP its share (for example XSP 50%, QQQ 50%) and save.
     It applies from the next 09:30 snapshot.
  3. **Turn on XSP** on the Strategies tab. The first start after this update never
     resumes XSP on its own: a status left from the retired XSP fly is reset to idle once.
     A halt flag left from then (`xsp_fly_halt`) must be cleared before XSP enters, and an
     unfinished XSP session left from then is resolved on XSP's first start (booked from its
     settlement value, or marked killed if the kill switch closed its legs).

**SPY 0DTE Iron Fly (archived)** (`spy_iron_fly`) is history only: it never opens a new fly.
Its sessions, Positions, P&L and backtest reports stay viewable, and its leftovers keep being
finished: broker expiry evidence and the delivered-share sale (also while its worker is
stopped), the ledger's SPY expiry retirement and the kill switch. The rest of this section
describes how it traded. It traded standard, physically
delivered SPY ETF options on the tagged Alpaca paper account. Tastytrade supplies SPY trades and option quotes.
The strategy sells the nearest at-the-money call and put at 09:45 ET and buys the wings
nearest $10 away, all in one net-credit limit order. Each short has a 1.5× entry-fill stop.
The size, risk, fee and quote settings retain their `XSP_FLY_*` environment
names. SPY sizes from the 09:30 fund snapshot (`floor(fund / $5,000)` flies, still bounded by the max-loss, buying-power and daily-loss checks); `XSP_FLY_STARTING_EQUITY` and `XSP_FLY_CAPITAL_PER_FLY` no longer affect live sizing.

- Each short closes when its own stop triggers. The other legs remain open through
  expiration unless an operator or a separate risk control closes them. The default
  minimum time to close skips half-day entries.
- **Broker-side stops** (`XSP_FLY_BROKER_STOPS`, on by default). As soon as the entry
  fills, each short gets an Alpaca `buy_to_close` **stop-limit** DAY order. It triggers
  $0.10 below the 1.5× stop (`XSP_FLY_BROKER_STOP_OFFSET`). Its limit is the stop plus
  max($0.30, 10% of the stop), the same cap as the app's capped stop close. Example:
  entry $3.00, stop $4.50, trigger $4.40, limit $4.95. A stub offer that triggers it
  can't fill it at the stub price. While it rests:
  - The app reads it back every 5 seconds and books its fills at Alpaca's price.
  - **Stub-offer guard:** a stub can still trigger the order and close the leg early
    at the real price. So if the short's quote near the trigger turns stubby
    (one-sided, or wider than the stop guard allows), the app cancels the broker stop
    and its own guarded stop handles the leg. Once the quote has been healthy for 3
    seconds, the broker stop is placed again. A missing or stale quote doesn't pause
    it: when the app is blind, the broker stop is the protection.
  - **Skipped stop → market close:** every second the app checks for a skipped stop:
    the ask at or over the stop on a fresh, two-sided, sane quote, confirmed by a
    second quote 1 second later, with the broker stop unfilled. This covers a gap past
    the limit and a broker stop that never triggered. The app then cancels the broker
    stop, confirms the cancel, books any fill, and sends a **market** `buy_to_close`
    (`XSP_FLY_STOP_CLOSE_MARKET`, on by default). A market order is sent only into a
    sane book; on a stubby quote it falls back to the capped limit. An unfilled market
    order is cancelled (confirmed) before the next one is sent, and the first miss
    alerts. The app takes over the same way if a broker stop is rejected, cancelled or
    expires.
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
    - The restart placement of missing stops is shared code, so it also applies to the
      archived SPY fly.
    - Not fully covered: an order Alpaca shows neither by client id nor in any listing
      for 30 seconds or more. The position check before the app's first close attempt
      catches a fill that landed before it, but not one that lands after that check.
- Paper stops use executable quotes through the equity close. The daily backtest models
  stops from minute bars, including the minute after the close, and values survivors at intrinsic value.
- At expiry, the runner waits for Alpaca to confirm which contracts expired, were
  exercised, or were assigned. Paper-account activity can arrive the following day.
  Any delivered SPY shares are reported separately. An unresolved delivery keeps the
  session's final P&L pending and blocks the next SPY entry. [Alpaca option events](https://docs.alpaca.markets/us/docs/non-trade-activities-for-option-events)
- Archived SPY can't be started, paused or stopped from the Strategies tab (409); boot
  manages its exits, and the kill switch still stops it.
  `GET /api/strategies/spy_iron_fly/sessions` returns its sessions and halt state.
  `POST /api/strategies/spy_iron_fly/clear-halt` clears its daily-loss flag.
- The default SPY backtest uses zero modeled spread cost and values remaining legs at expiration.
  The daily report tracks one iron fly per trade against $5,000 in starting equity.
  Both daily reports show gross P&L, broker commissions, estimated regulatory and clearing fees,
  and net P&L. YTD P&L, returns, drawdowns and the equity curve use net results.
  The full histories use Alpaca's November 17, 2026 standard retail ETF option schedule, with
  fee types rounded separately per strategy per session. [Alpaca brokerage fee schedule](https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf)
  The trading system fetches historical Alpaca bars one hour after each session closes
  and publishes `backend/data_cache/spy_iron_fly/daily_alpaca_zero_spread.csv`. To refresh manually,
  run `../.venv/bin/python -m scripts.refresh_spy_backtest` from `backend/`.
  SPY is retired (ADR-0013): no job refreshes this report any more; its data files stay on disk.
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
- **Daily backtest refresh job (QQQ, XSP).** One job refreshes every strategy's
  backtest (SPY is retired, ADR-0013): `deploy/backtest-refresher.sh`, the same loop on the Mac (LaunchAgent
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
- From `backend/`, run
  `python -m scripts.run_spy_fly_backtest fetch --start YYYY-MM-DD --end YYYY-MM-DD`
  to download historical SPY market data, then use `run` with the same dates to replay it.
  This separate archived comparison uses an isolated database, independent $5,000 sessions, actual SPY prints,
  a modeled $0.01 bid/ask spread per option leg, and the historical exit 30 minutes before the close.
  Open **Strategies → SPY 0DTE Iron Fly → Backtest results** to review the saved report.
  A session with an unconfirmed exit has unknown final P&L.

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

```bash
cd backend
../.venv/bin/python -m tests.test_kill_switch
../.venv/bin/python -m tests.test_backtest
DATABASE_URL=sqlite+aiosqlite:///./_t.db ../.venv/bin/python -m tests.test_journal
DATABASE_URL=sqlite+aiosqlite:///./_t.db ../.venv/bin/python -m tests.test_strategies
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
