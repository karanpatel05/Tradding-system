# Architecture overview

Status: current as of `origin/main` b6596d4, 2026-12-15.
Owner: ARCHITECT. Update this file in the same PR as any change to a component or data flow listed here.

Recent changes, up to 2026-12-15:
- **The final execution rule (ADR-0010, ADR-0011)** is live for both strategies (#95,
  #103), and XSP's stop close works at the mid. **Entries moved to the fresh natural
  price (ADR-0016; #124, #126, live since 2026-12-10 12:46 ET)**, until filled or
  15:00 ET. ADR-0017 (2026-12-15) removes the signal floor and turns the stub guard into
  a hold, for XSP (#136, #139) and QQQ (#141). XSP also trades half days
  (ADR-0018, #137) and re-centers an unfilled fly (ADR-0019, #138). All live on b6596d4
  since 2026-12-15 16:59 ET.
- **QQQ held to expiry shows its max loss the same evening (#131, #132):** at 16:04 ET (13:04 on a half day; on the first pass after a restart if the
  runner was down) a spread recorded at 15:55 as held to expiry that still has both legs in
  the money books its max loss as a
  **provisional** realized P&L (`pnl_status: "provisional"`), shown in Today, the
  combined day total, the calendar and the journal. The next morning's expiry booking
  replaces it with the actual figure, with no double count.
- **QQQ legs already flat at Alpaca before the expiry activities post (#133)** are
  "awaiting broker expiry booking" until 09:30 ET the next session day: no false
  `reconciliation_failed`, no drift warning, and the kill switch sends nothing for them.
- **Open P&L with an unquoted short (#143):** a leg with no quote uses its last valid mark
  this session; failing that, a long is valued at $0, and a short at $0 only when far out
  of the money (1% of spot beyond its strike). Such totals are marked approximate. Display
  only.
- **Real Alpaca fees (ADR-0012)** are booked next day (#98, #99, #100, #104). XSP's leg
  rows take their fees from the booked fills (#122).
- **ADR-0014:** step 1, one keep-alive HTTP client (#112), and step 2, the
  `trade_updates` listener in shadow mode (#113), are live. Shadow mode has been on
  since the 2026-12-09 13:33 ET restart. Its held-contract set is seeded from the ledger
  at every connect and reconnect and refreshed every 60 s (#121).
- **The SPY iron fly is removed (ADR-0013),** live on 9e24a7d. Past SPY days stay
  visible, and `broker/legacy_spy.py` retires past legs.

Any merge reaches the live service only after SYSTEM MAINTAINENCE releases it
(`scripts/release_live.sh`, ADR-0030), outside 09:30 ET to the close + 65 min (17:05;
14:05 on a half day; ADR-0007). A crash or reboot starts the same released commit again.

## 1. What the system is

A single-process paper-trading system for options strategies:

- **Orders** go only to an **Alpaca paper** account. The paper lock is enforced in code.
- **Market data** comes only from **Tastytrade**: quotes, option chains, candles and the DXLink stream. Tastytrade is never sent an order.
- A **FastAPI** backend runs the strategies, the broker ledger and the API.
- The same process serves a built **React** operator console from the same origin.
- On the operator's Mac, a LaunchAgent runs the server's **released** commit (ADR-0030) on port 8765, on the LAN.

Live strategies, both on the Alpaca paper account:

| Key | Strategy | Package | Settlement |
| --- | --- | --- | --- |
| `xsp_iron_fly` | XSP 0DTE iron fly (the live fly) | `backend/app/strategies/iron_fly/` | Cash-settled index (European, PM-settled) |
| `qqq_credit_spread` | QQQ first-hour $1 credit spread | `backend/app/strategies/qqq_credit_spread/` | Physically settled ETF; closed flat at 15:50 |

These two are the only strategies in `strategies/`. The legacy research strategies
(`breakout`, `daily_anomaly`, `ema_crossover`, `ema_scalper`, `mean_reversion`, `rr_test`),
their research scripts and the parameter optimizer were removed on 2026-12-15.

**Outside this repo:** the external real-money process `com.karan.spreadlive` (its own
LaunchAgent and code). This system must never modify, restart or share an account with
it. The app only reads its lock and process line, and refuses QQQ activation if that
process runs its Alpaca-paper copy (`--alpaca-paper`). See
`qqq_credit_spread/strategy.py`.

## 2. Component map

```
                      Browser (LAN device or the Mac)
                                   |
                     HTTP / WebSocket, port 8765, Host-checked
                                   |
+-----------------------------------v-------------------------------------------+
| uvicorn: app.main:app                                                        |
|                                                                              |
|  Middleware (outermost first):                                               |
|    HostGuard -> CORS -> browser-origin check (non-GET)                       |
|                                                                              |
|  Routers                                                                     |
|    auth, dashboard, journal/logs, strategies, system, ws,                    |
|    iron_fly, qqq_spread, allocation   + SPA static mount (registered last)   |
|                                                                              |
|  Lifespan tasks                                                              |
|    init_db + seed_strategy_state                                             |
|    startup recovery (engine/recovery.py)                                     |
|    resume active workers (engine/manager.py + worker or strategy runner)     |
|    Tastytrade readiness refresher        (broker/status.py)                  |
|    Alpaca status refresher               (services/alpaca_status.py)         |
|    minute archive                        (services/minute_archive.py)        |
|    fee reconciler (next day)             (services/fee_reconciler.py)        |
|    trade_updates listener, shadow mode   (broker/trade_stream.py)            |
|    QQQ expiry monitor                    (qqq_credit_spread/expiry.py)       |
|    09:30 fund snapshot scheduler         (services/fund_allocation.py)       |
|                                                                              |
|  Strategy runners               Market data               Broker             |
|    iron_fly.IronFlyRunner  --->  marketdata/facade  --->   broker/orders     |
|    qqq.QqqSpreadRunner          tastytrade/streamer       broker/ledger      |
|            |                    (one DXLink socket)       broker/alpaca_     |
|            v                            |                    client          |
|    SQLite: trading.db                   v                       |            |
|    (async SQLAlchemy)            Tastytrade (data)              v            |
|                                                         Alpaca PAPER (orders)|
+------------------------------------------------------------------------------+
```

### 2.1 Backend packages (`backend/app/`)

| Package | Responsibility |
| --- | --- |
| `main.py` | App factory, middleware order, router mounting, lifespan (startup and background tasks), `/health`. |
| `config.py` | Pydantic settings, read from the file that `settings_file.env_path()` names (default `backend/.env`; `APP_ENV_FILE` overrides it from the process environment): `APCA_*`, Tastytrade OAuth, `ENABLE_LIVE_ORDERS` (default **true**, meaning paper), `ALLOWED_HOSTS`, `XSP_FLY_*`, `QQQ_SPREAD_*`. The default database is `backend/dev.db`; the live service passes `trading.db` explicitly. |
| `settings_file.py` | The only writer of the settings file (ADR-0008). It saves only in a process started with `TS_LIVE_SERVICE=1` that is not an observer, and returns 409 otherwise. The write is atomic onto the symlink's real target, with an in-place fallback for the hosted single-file bind mount. |
| `auth/` | `host_guard.py` (DNS-rebinding guard); `routes.py` (Tastytrade connection status, credentials writer). There is no user login: see ADR-0001. |
| `broker/` | `alpaca_client.py`: HTTP client with the paper lock and the `tsys-` tag. `orders.py`: every order path and `flatten_all`. `ledger.py`: app-owned positions. `account.py`: views. `status.py`: Tastytrade readiness. |
| `engine/` | `manager.py`: task registry and kill switch. `worker.py`: generic and legacy strategy loop. `recovery.py` and `reconciliation.py`: broker vs local at startup. `order_store.py`: durable order intents. `risk.py`, `sizing.py`: legacy sizing. |
| `strategies/` | `base.py`: `BaseStrategy` contract. `registry.py`: the strategy list and state seeding. `iron_fly/`: XSP (SPY removed, ADR-0013). `qqq_credit_spread/`. Legacy packages. |
| `marketdata/` | `facade.py`: the only market-data entry point for consumers. Includes the mid sanity guard. |
| `tastytrade/` | `session.py`: OAuth session. `streamer.py`: one shared DXLink socket with quote, trade and candle caches. |
| `providers/` | Historical bars: Tastytrade history and the minute archive reader. |
| `options/` | Black-Scholes, chain and combo helpers. They are mostly left over from the removed Options builder. |
| `backtest/` | Generic backtest engine and metrics. |
| `services/` | Cross-cutting services. `fund_allocation`; `alerts`, which go to the journal and log; `journal`; `market` and `market_stream`; `minute_archive` and `minute_store`; `chart_data`; Strategies-screen contracts (`strategy_controls`, `strategy_summary`, `strategy_positions`, `strategy_directory`, `strategy_performance`, `strategy_session`); backtest report builders. |
| `routers/` | HTTP and WebSocket endpoints. Thin: they call services and strategies. |
| `db/` | `models.py`: every table. `base.py`: async engine, `session_scope`, and `init_db`. There is no migration framework: `init_db` runs `create_all`, then `_ensure_added_columns`, which adds columns introduced later (idempotent `ALTER TABLE ... ADD COLUMN`). |

### 2.2 Frontend (`frontend/src/`)

Built with React and Vite. `App.jsx` holds the navigation rail and the tabs below. The
toolbar is always visible and shows connection chips (`DataBrokerChips`) and the
Emergency stop (`KillSwitch`).

| Tab | Main components | Backend |
| --- | --- | --- |
| Dashboard (Overview) | `Dashboard`, `MarketOverview`, `MarketStatus` | `/api/dashboard/*`, dashboard WebSocket |
| Chart | `components/charts/` (`ChartWorkspace`, `PriceChart`, `Drawings`, `controls/`) | `/api/market/*`, market WebSocket, minute archive |
| Strategies | `StrategiesTab`, `StrategyDetail`, `StrategyPnl`, `LiveStrategyPositions`, `components/backtests/` | `/api/strategies/*`, `/api/strategies/{key}/sessions` |
| Allocation | `AllocationTab` | `GET/PUT /api/allocation` |
| Journal | `CalendarTab` | `/api/journal/*` |
| API (Connections) | `ApiTab` | `/api/auth/*`, `/api/system/*` |

`api.js` is the only HTTP client. `hooks/useWebSocket.js` and `hooks/marketTicks.js`
handle the WebSockets. `frontend/src/redesign/` is a standalone sample-data preview
and never calls the API.

## 3. Order path and the broker ledger

Every order from every strategy goes through `broker/orders.py` and ends in `_transmit`:

```
strategy executor
  (iron_fly/alpaca_executor.py, qqq_credit_spread/broker.py)
   -> quantity check
   -> trader-lock check (#42): refuse in observer mode, simulated fills included
   -> ENABLE_LIVE_ORDERS gate
        OFF: no order is sent; simulated or refused
   -> paper lock: alpaca_client.trading_base()
        refuses any host other than paper-api.alpaca.markets, and refuses when keys are missing
        (trading_base() also raises in observer mode, as a backstop)
   -> order_store.record_intent: a durable row, written before the request
   -> POST /v2/orders with client_order_id = "tsys-<ref>"
   -> mark_perm_id(ref, alpaca_id)
```

Key rules:

- **Shared paper account.** The Alpaca paper account can hold other tools' orders. The
  app submits, cancels, counts and flattens only orders whose `client_order_id` starts
  with `tsys-`. Re-pricing is cancel-confirmed, then a new tagged order. It never PATCHes,
  because a PATCHed replacement can lose the tag.
- **App ledger (`broker/ledger.py`).** Positions come from the fills of the app's own
  tagged orders, never from the account's raw positions. Expired legs are retired by
  the ledger: cash-settled index roots such as XSP are dropped at expiry, and QQQ legs
  are retired from broker expiry evidence. **Past SPY legs and delivered shares** are
  retired through the read-only, frozen `broker/legacy_spy.py` (ADR-0013). The order
  history keeps SPY's tagged fills forever, so this module stays permanently. The one untagged order the ledger
  counts is Alpaca's own expiration-day risk close (see §5.1).
- **Mleg sign convention.** On a multi-leg order, a negative `limit_price` is the least
  net credit accepted, and a positive one is the most debit paid. Alpaca paper confirmed
  this.
- **Index options** accept no IOC or FOK. Every order is a DAY limit that is polled,
  then cancelled with the cancel confirmed and the final state re-read. XSP ticks are $0.01
  below $3.00 and $0.05 from $3.00. Multi-leg entry limits stay in pennies.
- **Kill switch** (`engine/manager.py` → `orders.flatten_all`):
  1. cancel every worker task first;
  2. cancel the app's own orders;
  3. close the app's own net quantities with tagged orders, capped at the account's position.

  QQQ legs go out as separate market orders, shorts first, without waiting for a fill
  (XSP's longs are held until the shorts are bought back). So a kill can leave a QQQ short
  without its long: a known risk the user accepted on 2026-12-26. `engine/kill_exposure.py`
  alerts it at once (`kill_naked_short`) and again about a minute later.

  The kill's closes have no price at first. `engine/kill_prices.py` books QQQ's real prices,
  fees and P&L from Alpaca's fills of the kill's own orders, and retries until it can. Until
  then `services/unpriced.py` keeps the whole position out of every total: the views send
  `price_unknown` and `unpriced_count` (positions, not legs), and null instead of 0 when
  nothing else is known.

  It is idempotent and reports partial failure (`fully_flat`). It never uses Alpaca's bulk
  DELETE. When `kill_all` returns (workers cancelled and the flatten run), and before the
  ledger reads, it ends any saved entry wait (`dashboard._end_entry_waits`, ADR-0017), so
  a later Start can't resume it. QQQ legs
  awaiting broker expiry booking (§5) are reported, never ordered, and don't count as a
  failure.

## 4. Strategy runners

Each live strategy has one runner for each trading day. The clock, the feed and the
executor are injected into it, so a whole day can run in tests on simulated time. State
is saved after every change. A restart therefore never enters a day twice and resumes
open legs.

### 4.1 Iron fly (`iron_fly/`): XSP

- `logic.py` holds the pure math. `params.py` holds `IronFlyParams.for_xsp()`, read from
  `XSP_FLY_*`. `runner.py` holds `IronFlyRunner`. `store.py`
  holds the `xsp_fly_sessions` row, one per strategy per day, the leg `TradeRecord`s and
  the halt flags. `feed.py` reads raw NBBO from the streamer cache. It deliberately
  skips the facade's mid guard, because a 1.5× stop is a 50% move.
- **09:45 ET:** run the guards, size from the fund snapshot, save "entering", then work
  the 4-leg net-credit combo at the money with 10-point wings.
  - **Bad data or a stub at the signal waits instead of skipping (ADR-0017):** the day is
    saved as `waiting` before any order, and strikes and size are re-picked from live data
    each second until clean or the entry cutoff (15:00, or 12:30 on a half day), which
    ends the day skipped with no order. An unreadable fund snapshot still skips after its
    grace, and permanent reasons (a halt, no 0DTE expiry or strikes) skip at once. A
    crash or restart resumes the wait (#139); a pause, stop or kill switch ends it with no
    order.
  - **Entry price (ADR-0016, ADR-0017):** the combo is sent at the live natural credit
    (short bids − long asks), with no signal floor and a stub hold on every try, re-read
    every second and resent only on a 1¢ move, until filled or the entry cutoff:
    15:00 ET, or 12:30 on a 13:00 half day (ADR-0018). The quantity is fixed when the
    signal's wait clears and the day is saved as "entering", just before the first order,
    and kept through re-centers.
  - **Re-centering (ADR-0019):** while nothing has filled, the fly moves to the strike
    nearest spot when spot stays 1.0 pt or more from the body for 3 s (30 s cooldown),
    with the same quantity. The new legs are saved before the first order on them.
  - Every order is a complete 4-leg fly, and the quantity may fill across several orders.
    Flies that fill get their stops and loss checks at once while the rest keeps working.
  - Entry combos pass `position_intent="open"`, so they skip the per-try ledger scan,
    with a positions-read guard (#79, #111).
- **Intraday:** each short leg has its own 1.5× stop on the ask, with the stub-quote
  guard (#17). Wings are never stopped. There is no profit target.
- **XSP stops (#43, ADR-0011):** each short gets an Alpaca stop-limit `buy_to_close` as
  soon as its fly fills (`XSP_FLY_BROKER_STOPS`, on by default): trigger at the stop
  minus $0.10, with ADR-0006's capped limit.
  - A skipped, rejected or gapped stop is taken over by the app. It cancels and confirms
    the broker stop, then closes at the **fresh mid every second with no cap**, rounding
    up to the cent, or to the nickel at or above $3. It never sends a market order.
  - While that close works, no broker stop rests; `seconds_unprotected` is logged.
  - Emergency flattens stay marketable.
- **XSP close:** the runner settles the surviving legs at intrinsic value against the
  XSP settlement value, read 60 s after the close and retried for 60 min. An unsettled
  day is booked on the next start. There is no assignment and no share delivery.
  Alpaca does the real cash settlement; the app's number only sets the booked P&L.

### 4.2 QQQ credit spread (`qqq_credit_spread/`)

- **10:30 ET entry:** read the completed first hour from Tastytrade 1-minute candles.
  Green sells a $1 put spread, red sells a call spread, flat skips.
  - **Entry price (ADR-0016, ADR-0017):** the limit is the live natural credit (short bid
    − long ask), never below `min_credit` (0.02), with no signal floor and a stub hold on
    every try; bad quotes or bars at the signal wait instead of skipping. It's read
    every second and replaced only on a
    1¢ move, at most every 3 s, cancel-confirmed, until filled or the entry deadline:
    15:00 ET, or 12:50 on a 13:00 half day (min(15:00, the close − 10 min)), at the
    morning's quantity. No first order goes out in the last 15 s before that deadline.
  - Bad quotes, a stub, late first-hour bars or a mid credit under 0.02 at the signal
    wait (no order) until clean or 15 s before the entry deadline, then end the day as
    `entry_unfilled` with no order (ADR-0017). Kept skips: the flat first hour, the fund
    snapshot, the entry guards. A crash or restart resumes the wait; a pause, stop or
    kill switch ends it.
  - Quotes are primed at 10:29 (#109).
  - A runner that first starts after 10:40 marks the day missed (a resumed wait is
    exempt).
- **15:50 close:** the fresh mid every second, never above the $1.00 width. From 15:55
  it switches to the takeable debit, still capped at $1.00 (the user's last resort). On
  half days these times are 12:50 and 12:55.
- **Fees:** a $0.04 per contract per fill estimate is booked in the leg rows; the next
  day's real fees go into `strategy_fee_actuals` (ADR-0012).
- The session row (`qqq_spread_sessions`) is written before any order. Every open or
  closed decision reads the fills of the app's own tagged orders.
- If Alpaca liquidates the spread at 15:45 ET, the runner books it at Alpaca's fill
  prices (§5.1).
- **Held to expiry (#131):** at 16:04 ET (13:04 on a half day), a spread recorded at 15:55
  as held to expiry that still has both legs in the money books its max loss as a
  provisional realized P&L: (credit − width) × open qty × 100, less the estimated
  per-contract settlement fees, plus any P&L already booked from partial closes
  (`store.provisional_max_loss`). Its legs stay open until the broker evidence books them
  (§5).
- `logic.py` is a port of the external runner's rules. Parity with it is checked by
  `tests/test_qqq_spread_logic.py`. There is no ML exit.

## 5. Expiry evidence

Physically settled ETF options (QQQ, and in the past SPY) are booked at expiry **only from
Alpaca broker evidence**, never from intrinsic value:

- `iron_fly/expiry_evidence.py` is a read-only reader of Alpaca non-trade activities
  (OPEXP, OPASN, OPEXC, OPXRC) and the linked stock trades. It is shared: the underlying
  and the tag prefix are parameters, and QQQ's `expiry.py` imports it.
- `qqq_credit_spread/expiry.py` runs `monitor_qqq_expiries` at startup and every 5
  minutes, whether or not the worker runs. The outcome is one of four:
  - `settled`;
  - `shares_open`: a pin left shares, which raises an alert. The shares are never sold
    automatically;
  - pending: paper activities can post the next morning;
  - ambiguous: one alert per issue.
- **Provisional to actual (#131):** the morning booking adds the broker outcome to the
  P&L booked before the provisional figure (`data.provisional_pnl.base`) and records
  `confirmed` or `adjusted`, so nothing is counted twice. A share delivery marks the
  provisional figure `superseded`.
- **Awaiting booking (#133, `expiry.awaiting_booking()`):** from the expiry close until
  09:30 ET the next session day, a leg of a QQQ session awaiting expiry evidence that is
  flat at Alpaca in exactly the app's quantity is "awaiting broker expiry booking". Recovery
  lists it under `awaiting` (no `reconciliation_failed`), the positions view omits it
  without a drift warning, and the kill switch reports it without ordering. Any other case
  fails closed, as before.
- XSP needs none of this: it is cash-settled and handled by the runner.

### 5.1 Alpaca's expiration-day liquidation (#52, #51, #56, #65)

From 15:45 ET on expiration day, Alpaca itself closes near-the-money expiring options on
broad-based ETFs when the account can't carry the assignment. It sends an untagged
market order with `origin: "broker"` and `broker_reason: "options_expiration"`. On
2026-12-03 it closed the app's 51 QQQ spreads this way. That happens before the QQQ
runner's 15:50 flat exit.

- **Ledger (#52, `broker/ledger.py`).** `_order_history` collects these broker closes
  in the same paging pass as the tagged orders. `app_net_positions()` applies them last:
  - reduce-only, capped at the app's own net position, never opening or flipping one
    (the account is shared);
  - option legs filled on the contract's own expiration day only;
  - replayed per symbol in fill-time order with the app's tagged fills, and applied
    after confirmed expiry proofs. If a proof and a broker close overlap, the symbol is
    held at 0.

  `app_orders()` and `app_open_orders()` still return tagged orders only, so the app
  never cancels or adopts Alpaca's order. Any other untagged order, such as a margin
  call or another `broker_reason`, is still ignored and so still raises a
  reconciliation alert. Each broker-close log line is written once per process (#65).
- **QQQ booking (#51, `qqq_credit_spread/runner.py`).** `_book_broker_liquidation()`
  books the leg records at Alpaca's per-leg fill prices (`ledger.broker_expiration_fills`),
  capped at the session's own `open_qty`. A partial liquidation leaves the rest open.
  It runs before every flat or unpriced path: the 15:50 close, the intent-mismatch
  re-check, the watcher's flat path and `_resolve_stale` on a later start. A broker fill
  with no price sets the session to `error`, sends one alert and leaves the records open:
  they are never closed unpriced.
- **Expiry booking (#56, `qqq_credit_spread/expiry.py`).** In a short-only liquidation,
  Alpaca closes only the short and lets a far-out-of-the-money long expire.
  `_liquidated_legs` books, at expiry, a leg that Alpaca's expiration close took out
  entirely, at Alpaca's fill price. Any quantity the runner already booked
  (`broker_liquidation.qty`) is subtracted first. The remaining long goes through the
  normal expiry evidence. A partial one-leg close, or a close without a usable price,
  stays Ambiguous, with one alert that persists across restarts (`data.expiry_alerts`).
- Partly closed leg rows keep the full quantity and a blended exit price (#67).
- Deploy rule: the ledger and the booking change must always ship together. The ledger
  alone would make the runner book a liquidation at its own last limit, or unpriced.

## 6. Fund allocation (09:30 snapshot)

`services/fund_allocation.py`, `routers/allocation.py`, tables `fund_allocations` and
`fund_snapshots`. See ADR-0004.

- The Allocation tab stores one percentage for each **listed** strategy, which today
  means XSP and QQQ. A `spy_iron_fly` key is refused. The
  total must be 100%. Until the first save the split defaults to 50/50.
- `run_snapshot_scheduler` reads Alpaca equity at **09:30 ET** on each trading day. It
  freezes `fund = equity × percent` and the whole-unit position for each strategy. The
  write is a get-or-create, unique per day.
- Position = `floor(fund / UNIT_CAPITAL)`, with XSP at $3,000 per fly and QQQ at $1,000
  per spread. A positive fund below one unit sizes 1. For QQQ, that 1 spread trades only
  if the fund covers its max loss. Each runner gets it through `fund_fn = fund_sizing(key, day)`. The iron fly
  still applies its max-loss, buying-power and daily-loss checks, which can only lower
  the size.
- If equity can't be read, no snapshot is written. The strategy retries inside its entry
  window, then skips the day with "fund snapshot unavailable". It never guesses.
- A saved change applies from the next morning's snapshot.

## 7. Startup, recovery and workers

`main.lifespan`, in this order:

1. `init_db()` and `seed_strategy_state()`. This step includes `_stop_relisted_xsp_once`.
2. **Startup recovery** (`engine/recovery.run_recovery`). It first books any confirmed
   QQQ expiry evidence that arrived while the service was down. It then compares
   the app's broker ledger with local open `TradeRecord`s and fly sessions, retrying
   when an expiry booking lands during the comparison. QQQ legs awaiting broker expiry
   booking (§5, #133) are listed as awaiting, not as a discrepancy. Any discrepancy is recorded
   with `send_alert`, in the journal and the log. Since SAFE_MODE was removed
   (ADR-0002), a mismatch **alerts but does not block trading**. A clean comparison
   schedules a backfill.
3. **Resume workers** (`_resume_active_workers`). An archived or managed-exit strategy
   that is `exiting` restarts only `manage_existing()`. A ready strategy whose saved
   status is `scanning` or `active` restarts unless `resume_block_reason()` says
   otherwise.
4. The background tasks listed in §2.

**Single-trader lock** (#42, ADR-0005). Before any of the steps above, the
backend takes an exclusive `flock` on `<sqlite db>.trader.lock`.

- If another live process holds it, this backend starts as an **observer**:
  - no recovery, workers, monitors or snapshot;
  - every order path is refused;
  - non-GET requests return 503;
  - `/health` shows `"trader": false`.
- The lock is skipped for non-sqlite databases and fails open on an OS error.
- Tests opt out with `TRADER_LOCK=off`.

It was added after a preview on the same `.env` and `trading.db` traded next to the
live service on 2026-12-03. An observer never promotes itself to trader.

## 8. Security model

See ADR-0001.

- **No app login.** LAN access is tokenless by the user's choice (commit 1285647).
  Anyone who can reach port 8765 can operate the trading controls. LAN mode is for a
  trusted network only.
- **HostGuardMiddleware** runs first, for HTTP and WebSocket requests. It accepts only:
  - an IP address;
  - `localhost` and `*.localhost`;
  - `*.local`;
  - names in `ALLOWED_HOSTS`.

  Anything else gets 400, or close code 1008 on a WebSocket. This blocks DNS rebinding.
- **Browser-origin check:** a non-GET request with an `Origin` must match the Host or
  the CORS list.
- **Hosted (Docker):** Caddy handles TLS and Basic Auth. `ALLOWED_HOSTS` is set to
  `SITE_ADDRESS`. Postgres, so no trader lock.
- **Secrets:** Alpaca keys go only in request headers and are never logged or returned.

## 9. Deployment: the live LaunchAgent

`com.tradingsystem.web` is installed by `scripts/install_autostart.sh`, which copies
`scripts/run_live.sh` to the user's Application Support folder. Installing restarts the
service, so it refuses while the restart window is closed. It installs only from a checkout
that is on `origin/main`, keeps the old launcher and plist in `backups/`, and keeps the
plist's account mode unless `--account-mode paper|live` is given; an `ALPACA_ACCOUNT_MODE`
in the shell is ignored. On every start `run_live.sh`:

1. Reads the release record, `~/Library/Application Support/TradingSystem/released`
   (ADR-0030): `released=<commit>` and `previous=<commit>`. It never contacts GitHub. If
   the record is missing, damaged or names a commit the repo lacks, it starts the commit
   the live worktree is already on (never the newest `main`) and passes the problem to
   the app; if the worktree can't be read either, nothing starts.
2. Pins a service-owned worktree, `<repo>-live`, detached at that commit, and locks it
   against `git worktree prune`. Local edits there are discarded. It exports
   `TS_RELEASE_RUNNING`, `TS_RELEASE_RECORDED` and `TS_RELEASE_PROBLEM` for the status
   page. They show what that start did; a record changed later shows only in
   `release_live.sh status`, which SYSTEM MAINTAINENCE runs after every release.
3. Symlinks the repo's **real** `backend/.env` and `.venv` into the live worktree.
4. Rebuilds the frontend when the commit changes, and runs `npm ci` when the lockfile
   changes.
5. Exports `DATABASE_URL` (the repo's `backend/trading.db`), `HISTORY_CACHE_DIR` and
   `TS_LIVE_SERVICE=1`, which marks the only process allowed to save settings
   (ADR-0008). It then runs `scripts/run_web.sh` (uvicorn on `RUN_WEB_HOST:8765`; LAN
   uses `0.0.0.0`).

`scripts/release_live.sh` moves the record, run by SYSTEM MAINTAINENCE from the live
worktree:

- `status`: the released, previous, running and newest commits, and "next start runs
  <commit>" when the record differs from what is running;
- `release <commit>`: checks that the commit is on `origin/main`, that the restart window
  is open (from the released code's calendar module and the clock, never the app; the
  strict 17:05 rule if the calendar can't be read) and that no backtest refresh is
  running; then, last, writes the record (temporary file, then rename) and restarts. If
  the restart can't be sent, or starts a different commit, the old record is put back;
- `rollback --to <commit>`: the same with the previous commit, without GitHub or the app.
  It must name the previous commit (as `status` shows it): a rollback swaps the two
  commits, so a second one would go forward again to the version just rolled back from.
  A running refresh only warns. Inside the closed window it needs `--closed-window` and the
  user's OK for that rollback, and is never started from 09:40 to 09:50 ET, so it can't run
  into 09:45–09:50;
- `init`: records the commit that runs now when there is no record. `install_autostart.sh`
  does the same on its first install, so the switch-over brings back the same commit.

Run it from the live worktree. While that worktree is on a commit from before this script
(the first switch-over, or after rolling back past it), run it from a throwaway worktree at
`origin/main`: it always acts on the main repo, `<repo>-live` and the record.

Its last line says how it ended: `RELEASED <commit>: trader true`, `REFUSED: …`,
`RELEASED <commit>: TRADER FALSE …`, `NO ANSWER YET: …` or `FAILED: …`. Only one runs at a
time (a lock in the support folder). A release isn't started from 09:15 ET, and from 09:15 a
rollback counts as inside the closed window. Both refuse 09:40–09:50 by the clock alone too,
in case the window check can't run. A restart can take minutes and must not still be
running at the open.

To undo the switch-over to this launcher: put back the launcher and plist from `backups/`,
rename `released` (for example to `released.undone`) so a later reinstall can't bring back
a stale commit, and restart.

Operational rules, which are team rules rather than code:

- Only SYSTEM MAINTAINENCE releases or restarts the service, with the user's approval.
- Never restart from **09:30 ET until the session close + 65 min**: 17:05 ET on a normal
  day, 14:05 ET on a 13:00 half day (ADR-0007). The window was widened from 16:00 on
  2026-12-04, because XSP reads its settlement value from the live stream until about
  close + 61 min and the backtests publish from close + 60 min.
- No live interaction at all in 09:45–09:50 ET (the XSP entry).
- After a restart, check `/health`:
  - `live_orders_enabled` is unchanged;
  - `"trader": true`. `false` means the live server came up as a read-only observer and
    places no orders; an alert also fires (#57);
  - `"settings_writable": true`. `false` means the launcher didn't set
    `TS_LIVE_SERVICE`. Settings saves are then refused, but trading continues.
- The installed plist (host, account mode) can differ from the repo defaults. SYSTEM
  MAINTAINENCE checks the installed state; this document describes the scripts.

## 10. Development and test safety

- Tests run only from a git worktree with its own `backend/.env`, or none.
  `tests/__init__.py` refuses a symlinked `.env` and the main checkout's `.env`. It
  also blanks the credentials and turns routing off, and an autouse fixture redirects
  the settings writers (PR #16).
- **Start new work from `origin/main`, never from local `main`.** The main checkout's
  local `main` is stale and has diverged from GitHub. Fetch first, then create the
  branch and its worktree from `origin/main`:

  ```bash
  git fetch origin && git worktree add -b <branch> <path> origin/main
  ```

  A worktree created some other way (for example by the app) is moved onto
  `origin/main` before any work starts.
- **Never start a backend preview from the main checkout.** Never point a dev or
  preview backend at the real `backend/.env` or `trading.db`. Since #42 the
  `.claude/launch.json` "backend" preview uses a scratch DB (`backend/_preview.db`),
  `ENABLE_LIVE_ORDERS=false` and blank Alpaca keys. Since ADR-0008 it loads
  `backend/.env.preview` (git-ignored; missing means no Tastytrade data) instead of
  the real `.env`, and it can't save settings. The tracked config only works from the
  main checkout: it uses the checkout's `.venv/bin/python` and an absolute
  `FRONTEND_DIST`. So don't use it.
  Run a backend only from your own worktree, with your own launch command, a private
  `.env` copy, a scratch DB and routing off.
- Changes reach main only by PR (ADR-0007).

## 11. Data stores

| Store | Where | Contents |
| --- | --- | --- |
| `trading.db` (SQLite, async SQLAlchemy) | `backend/trading.db`, shared with the live service | `strategy_state`, `trades` (`TradeRecord`), `order_intents`, `xsp_fly_sessions`, `qqq_spread_sessions`, `fund_allocations`, `fund_snapshots`, `system_flags` (halt flags), `logs` and `journal_notes`, `worker_state`, `market_bars_1m`, `minute_archive_symbols`, legacy `option_positions` and `builder_positions` |
| `backend/data_cache/` | Repo, shared | Published backtest CSVs (`qqq_credit_spread/`, the XSP full backtest), history cache. The old `spy_iron_fly/` files stay on disk, unused |
| `backend/.env` | Repo, git-ignored, symlinked into the live worktree | Keys, routing switch, Tastytrade OAuth pair. Only the live service (and the hosted stack) writes it, from the API tab (ADR-0008). Each process keeps its Tastytrade session in memory; nothing is persisted (ADR-0009). |
