# ADR-0014: Alpaca `trade_updates` stream for order state (XSP and QQQ)

> **Changed by [ADR-0029](0029-remove-order-routing-switch.md)** (approved 2026-12-26, not built):
> the stream will no longer depend on `ENABLE_LIVE_ORDERS`.

Status: **Accepted; rollout in progress.**
- Step 1, the persistent HTTP client, is merged (#112): about 250 ms per call before,
  about 60 ms after.
- Step 2, the shadow listener, is merged (#113) and **on**: SYSTEM MAINTAINENCE
  restarted onto 9e24a7d at 2026-12-09 13:33 ET with `TRADE_STREAM_SHADOW=true`. That
  was mid-session, at the user's override. The stream reports one connection to
  `wss://paper-api.alpaca.markets/stream`, connected, with 0 reconnects. It logs only;
  the strategies are unchanged.
- **Connection limit:** Alpaca's docs say nothing about a `trade_updates` connection
  limit. BACKEND's read-only probe on 2026-12-09 had two simultaneous paper connections
  both accepted and both open for 15 s, with no 406. No further probe is planned. The
  design keeps one trader-only consumer by choice.
- Steps 3 (QQQ), 4 (XSP) and phase B follow.

The user approved the design task on 2026-12-08
("Yes, assign all"), relayed by the PM. This is ADR-0010's event step (step 7).
**It changes no trading rule:** the prices, cadences, deadlines, stops and guards stay
exactly as ADR-0010 and ADR-0011 set them.
Date: 2026-12-09 · Base: `origin/main` b52ef3d · Builds on: ADR-0005 (single trader),
ADR-0010 (conditions 1–6)

## Context

Measured at the open on 2026-12-08 (relayed by the PM):

- order GETs took about 0.75 s each (p95 3.5 s, max 8.5 s), on top of 0.5 s poll steps;
- XSP lost about 4.4 s of its 12.3 s entry to GETs;
- QQQ saw its fill 2.5 s late.

The exact-mid rule resends on every 1¢ move, so time spent seeing fills and cancels
delays every resend.

**Today:** both strategies learn order state only by polling REST:
- XSP: `AlpacaFlyExecutor.get_order`, `find_by_ref` and `_cancel_confirmed`;
- QQQ: `broker.get_order` and `cancel_confirmed`, plus #77's fast reads.

**Also on main:** `alpaca_client.request` still opens a **new HTTP client per request**
(`alpaca_client.py:89`). ADR-0010's step 5 (a persistent client) isn't built, so every
GET pays a fresh TLS handshake. That is likely a large part of the 0.75 s, and it is the
cheapest fix (see Rollout).

## Decision

### 1. One shared listener in the broker layer

- A new `backend/app/broker/trade_stream.py` (BACKEND) holds one websocket to Alpaca
  paper's trade stream. It authenticates with the paper keys and listens to
  `trade_updates`. Paper sends binary frames.
- **The paper lock covers the stream too:** the websocket URL is derived only from the
  paper-locked trading base (`trading_base()`). If the configured base isn't Alpaca
  paper, the listener refuses to connect, as `PaperLockError` does for REST.
- It runs only in the trader: it starts inside `_trader_services()` after the lock is
  taken, and never in observer mode. It runs only with `ENABLE_LIVE_ORDERS` on and keys
  set, and stops before the lock is released (ADR-0010 condition 1).
- It keeps only the app's own events: `client_order_id` starts with `tsys-`, plus a
  broker-origin event for a symbol the app holds, as a wakeup for #52 liquidations.
  Everything else is dropped. The held contracts are seeded from the ledger
  (`app_net_positions()`) at every connect and reconnect and refreshed every 60 s (#121),
  so a liquidation of a position opened before a restart is still seen. (BACKEND's
  2026-12-09 shadow finding: a 15:45 liquidation of such a QQQ position had been
  filtered out.)
- For each order it keeps the **latest snapshot by rank**: status rank (new < partially
  filled < terminal), then filled_qty, then event timestamp. A duplicate or out-of-order
  event never moves an order backwards.
- Account identifiers in the payloads are never logged.

### 2. Waiter interface (no strategy calls the socket)

- `register(client_order_id)` is called **before** the POST, so an event that arrives
  before the POST returns isn't lost.
- `wait(client_order_id, until=..., min_change=...)` returns as soon as the order's
  snapshot changes (status or filled_qty), or at the timeout. It is a coalescing
  wakeup: several events become one return.
- `snapshot(client_order_id)` returns the latest event-derived order state.

Strategies replace their fixed poll sleeps with `wait(...)`, keeping their deadlines.
The XSP executor's 0.5 s step and QQQ's reads become `wait` with the same caps.

### 3. What an event may drive: two phases

- **Phase A (default): events are wakeups only** (ADR-0010 condition 2, unchanged).
  - On a wakeup the strategy does the REST read it does today, and decides and books
    from that.
  - This removes the poll-step wait (up to 0.5 s, and longer between QQQ reads), but
    not the GET itself.
  - Combined with the persistent client, the GET should drop well below 0.75 s.
- **Phase B (needs the PM's or user's explicit OK; this ADR doesn't adopt it): act on
  terminal events for control only.** On a terminal event (filled, canceled, expired,
  rejected) for the app's own order, the strategy may take its next **control** step
  from the event snapshot's status and filled_qty, without waiting for the REST read:
  - computing the remainder and sending the next resend after a confirmed cancel;
  - sizing the new flies' broker stop-limits after a fill.

  Fill **prices** and P&L are always booked from the REST read, which follows
  immediately. A REST read that disagrees with the event halts that strategy with an
  alert (the event is never silently trusted over the broker).

  This saves the GET on the critical path, which is the ~0.1 s target. It relaxes
  condition 2 for control only, which is why it needs explicit sign-off. It requires
  phase A's shadow data first (section 6), including proof that multi-leg (mleg)
  payloads carry complete leg and filled_qty data.

### 4. How the order steps use it (phase A wording; phase B only shortens the REST step)

- **Cancel-confirm:** send the cancel, `wait` for a terminal snapshot, then the REST
  read confirms terminal status plus filled_qty, any racing fill is booked, then the
  remainder is resent. The invariant stays: nothing new is sent until the old order is
  terminal.
- **Fill and partial fill:** a `partially_filled` or `filled` event wakes the
  strategy, and the REST read books the fill.
  - **XSP**, with ADR-0011's iron-fly-only entry (#103): newly filled whole flies get
    their broker stop-limits and loss checks at once, and the remainder keeps working.
  - **QQQ** books its leg rows as today.
- **XSP broker stops:** a fill event on a resting stop-limit wakes an immediate REST
  readback, which books it, so the backstop no longer fires after Alpaca has already
  filled (the 12-04 and 12-08 cases). The 5 s readback stays as the fallback.
- **The QQQ close and the 15:55 last resort:** same pattern.

### 5. Fallback, reconnect, missed events

- **Liveness:** websocket ping/pong plus a staleness timer. If the stream is down or
  stale, every `wait` behaves exactly like today's poll, with the same cadence and the
  same 429 backoff. Trading never depends on the stream being up.
- **Reconnect** with backoff (1 s up to 30 s), with one alert after a sustained outage.
- **Missed events:** events before the subscription ack, and any during a disconnect,
  are gone. So after every connect or reconnect ack, the listener reconciles every
  registered or working app order by REST (open orders, then `find_by_ref` per waiter),
  updates the snapshots and wakes the waiters.
- **429s:** the stream reduces GETs. During fallback and the reconnect reconcile,
  requests keep #81's counting and backoff, and a 429 is never an order outcome.

### 6. Startup, cache, kill switch

- **Startup:** recovery and resume run first, on REST as today. The listener starts
  after, and its first-connect reconcile covers anything resting.
- **Order-history cache (#101): untouched by events.** The cache already re-reads
  every non-final app order on each read (its live ids set the `after` boundary), and
  new orders arrive in its tail, so an event would add nothing. The cache and the ledger
  stay REST-authoritative, with no second write path.
- **Kill switch:** unchanged and REST-driven. The listener is a read-only broker
  service, not a strategy worker. It keeps running during a flatten, and its wakeups
  only shorten the flatten's own polling, if wired.
- **Connection limit:** whether Alpaca allows more than one `trade_updates` connection
  per account (the account is shared) is **unverified**. BACKEND checks it before
  build; if only one is allowed, a second consumer would drop ours.

## Testing

- Unit tests with a fake stream (a local websocket server, or an injected frame
  source):
  - events before the POST returns;
  - duplicates and reordering (no regression);
  - missed events recovered by the reconnect reconcile;
  - malformed frames;
  - binary frames;
  - stale streams and disconnects (fallback to polling at today's cadence);
  - shutdown, and observer mode (never starts).
- Strategy tests swap the fixed sleeps for the waiter, and must show **identical
  decisions and order sequences** to today on replayed sessions, with only the timing
  shorter. The XSP partial-fill and stop-sizing paths and the QQQ close are covered.
- Mutation checks: removing register-before-POST, or the terminal-before-resend check,
  must fail a test.
- **Shadow mode before any behaviour change:** the listener runs live, read-only, and
  logs event time versus poll-detected time per order, plus mleg payload completeness,
  for several sessions. TRADING MONITOR reports it. The agent places no orders to test
  it.

## Rollout

1. **ADR-0010 step 5, the persistent HTTP client** (BACKEND). It cuts the GET itself,
   needs no stream, and is a prerequisite either way. Requirements:
   - keep the per-request `trading_base()` / `base_url()` choice and the paper-lock
     check, so a base change between calls is still refused;
   - build headers per request, because credentials can change from the API tab;
   - one client per event loop, closed on shutdown;
   - keep #81's `latency.on_http` timing;
   - give tests a seam, because many patch `httpx.AsyncClient`.
2. **The listener in shadow mode** (BACKEND): it logs only, and the strategies are
   unchanged. It verifies the connection limit, the payloads and the latency.
3. **QQQ first** (QQQ LIVE): its waits move to `wait` (phase A). There's one order at a
   time, one entry and one close a day, and no stops, so it's the simplest to verify.
4. **XSP** (XSP session): the entry executor's waits and cancel-confirm, then the
   broker-stop fill readback.
5. **Phase B** only after the shadow data and an explicit OK.

Each step is its own PR, reviewed by CODE REVIEWER and tested by QA. Each deploys with a
SYSTEM MAINTAINENCE restart outside 09:30–17:05 ET.

## Consequences

- The fill and cancel detection delay shrinks from the poll step plus the GET to
  roughly the GET (phase A), or roughly the event latency (phase B, if approved).
- One more long-lived connection and its failure modes; polling stays as the safety
  net.
- No trading rule changes: the same prices, deadlines, stops, guards and booking
  sources.
