# Order-execution delivery checklist

All tasks are proposed. Acceptance criteria apply to implementation PRs.
The current deliverable is the [plan](plan.md) and proposed ADR.

## 1. Establish latency measurements

Owner BACKEND, QA. Medium scope. Dependency none.
Likely files are `broker/orders.py`, both strategy execution loops, and one focused
test module under `backend/tests`. Paths here are relative to `backend/app` unless
otherwise stated.

- [ ] Measure decision-to-submit and response-to-observation stages with monotonic
  time, bounded output and credential-free fields.
- [ ] Produce replay p50/p95, counts and HTTP-request volume, identifying intended
  strategy waits and data-readiness waits.
- [ ] Verify with fake clocks and transports that timing leaves order sequences,
  durable intent ordering and rejection/unknown outcomes identical.

## 2. Reuse the Alpaca HTTP connection pool

Owner BACKEND. Medium scope. Depends on task 1.
Files `broker/alpaca_client.py`, `main.py`, `backend/tests/test_alpaca_client.py`.

- [ ] Repeated same-loop calls reuse a scoped client, with clean shutdown and
  isolated client lifecycle across test loops and process startup/shutdown cycles.
- [ ] Request-time credentials, Host/path restrictions, paper lock and observer
  guard retain coverage. Pool limits and timeout outcomes are explicit.
- [ ] Use an isolated localhost fake server to verify connection reuse, then run
  existing client, gating, orders, trader-lock and strategy executor tests.

## Checkpoint after tasks 1 and 2

- [ ] Review baseline and improvement evidence, including failures and saturation.
- [ ] Pass both CI jobs and obtain independent approval at the exact commit.
- [ ] Obtain explicit merge approval and separate deployment approval.

## 3. Prepare QQQ quote inputs efficiently

Owner QQQ STRATEGY. Medium scope. Depends on task 1.
Files `strategies/qqq_credit_spread/feed.py`, its runner, and a focused feed test.

- [ ] Bound concurrent subscription waits and reuse the existing session/streamer.
  Prepare the day's symbol map with date rollover and failure recovery covered.
- [ ] Select final symbols from the completed signal and validate each quote at
  order-decision time using the existing freshness rules.
- [ ] Fake delayed quotes, missing chain data, stale data and late candle delivery.
  Verify that quote readiness improves while eligibility and pricing match baseline.

## 4. Provide trader-owned order-event notifications

Owner BACKEND with ARCHITECT review. Medium scope. Depends on tasks 1 and 2.
Files a broker notification module, `main.py`, and focused lifecycle/event tests.

- [ ] Decode paper binary messages, validate subscription acknowledgement, and
  implement bounded coalescing and register-before-submit notification semantics.
- [ ] Preserve ownership checks and observe broker liquidations through existing
  provenance rules. Reconnect and overflow trigger authoritative reconciliation.
- [ ] Test events before acknowledgement, duplicates, reordering, missing events,
  malformed messages, disconnects, shutdown and observer mode with fake streams.

## 5. Accelerate QQQ order observation

Owner QQQ STRATEGY. Medium scope. Depends on task 4 and reviewed accounting fixes.
Files the QQQ runner, broker and `backend/tests/test_qqq_spread_runner.py`.

- [ ] Events wake status reads promptly while existing repricing deadlines,
  cancel confirmation and unknown-order handling govern further actions.
- [ ] Confirm the proposed 250 ms waiter-wakeup target in replays, measure REST
  follow-up separately, and keep request volume within the documented budget.
- [ ] Test partial fills, cumulative prices across multiple liquidation sweeps,
  events during cancellation, absent leg prices, duplicate booking and polling fallback.

## 6. Accelerate XSP executor and stop observation

Owner XSP STRATEGY. Medium scope. Depends on task 4.
Files `strategies/iron_fly/alpaca_executor.py`, runner, and focused executor/stop tests.

- [ ] Wake existing executor/status reconciliation for relevant order events while
  respecting resting deadlines and one-second stop-quote confirmation.
- [ ] Preserve capped stop-limits, quote guards, stop adoption, fill booking,
  cash settlement and archived SPY behavior.
- [ ] Test stop/kill-switch races, event loss, stale quotes, unknown placements,
  restart recovery and mutation of cancellation and paper-routing guards.

## 7. Evaluate reuse of ledger reads

Owner BACKEND. Medium scope. Depends on baseline evidence and task 4.
Files `broker/ledger.py`, one measured caller per PR, and focused ledger tests.

- [ ] Demonstrate repeated scans on one decision before proposing the change.
- [ ] Reuse only complete snapshots within one unchanged read-only phase. Refresh
  after writes/fills and retain shared-account, expiry and incomplete-history guards.
- [ ] Verify fresh reads before quantity-dependent actions with concurrent fills,
  pagination failures, broker closes and external account-position changes.

## Completion checkpoint

- [ ] Independent review and both CI jobs pass for every proposed merge head.
- [ ] After approved deployment, TRADING MONITOR reviews naturally occurring paper
  activity using safe GET requests and logs outside the 09:45–09:50 ET no-touch window.
- [ ] Compare latency, request counts, rejections, 429s, slippage and partial fills
  against baseline. Review regressions before the next rollout.
- [ ] Any rollback restart follows separate user approval and the allowed windows.
  Verify trader ownership, writable settings and working protection after deployment.
