# Faster order execution

Status — proposed for user review, December 7, 2026.
Implementation owner — Claude Code, using the team ownership below.
Independent review — pending after a reviewer usage-limit interruption.
Source revision — `193402b1b3ec3929e4afb82531b1198cdbb51dc1`.
Design — [ADR-0010](../docs/decisions/0010-order-execution-latency.md).
Delivery checklist — [tasks](todo.md).

## Intended outcome

Reduce avoidable time between an eligible trading decision and submission, and
between broker state changes and the application's response. Measure broker
acknowledgement and fill time separately. Quote availability, resting limits,
liquidity and broker processing all affect time to fill. Performance gains and
live latency percentiles require a measured baseline.

The first delivery covers timing measurements and persistent HTTP connections.
Follow with quote preparation and event-driven order observation. Each improvement
ships in a small PR through the existing review and approval process.

## Findings from the current code

| Location at the source revision | Observed behavior | Proposed response |
| --- | --- | --- |
| `backend/app/broker/alpaca_client.py:85` | Every request creates and closes an `httpx.AsyncClient`, preventing connection reuse across requests. | Give the client an explicit process/event-loop lifecycle and reuse its connections. |
| `backend/app/strategies/qqq_credit_spread/runner.py:411` | `_work_order` sleeps for `reprice_seconds`, default 15 seconds, before reading the submitted order. An early fill can wait almost a full interval to be observed. | Wake promptly on order events while keeping a separate deadline for permitted repricing. |
| `backend/app/strategies/qqq_credit_spread/feed.py:64` | The two quote requests run sequentially, each with a three-second timeout. A first-use chain lookup also has a 15-second timeout. | Concurrent bounded waits on the existing streamer, plus preparation of the day's symbol map. |
| `backend/app/strategies/iron_fly/alpaca_executor.py:183` | Orders are checked every 0.5 seconds for a four-second resting window, followed by confirmed cancellation when necessary. | Use events to wake the existing observer early, preserving its resting deadline. |
| `backend/app/strategies/iron_fly/runner.py:1260` | A further five-second default pause follows an unfinished entry attempt. | Instrument separately. Changing this pause is a strategy-execution policy decision. |
| `backend/app/strategies/iron_fly/params.py:77` | Resting broker stops are read every five seconds. | Measure and then wake readback promptly on relevant events. |
| `backend/app/broker/ledger.py:38` | Position reconstruction pages order history. Several execution helpers independently request that history. | Count scans per decision first, then consider reuse within a single read-only decision phase. |

QQQ also waits for completed first-hour candle evidence and uses a 15-second
settlement fallback in `_first_hour_bars`. Preserve that signal-completeness rule.
The static durations above describe configured waits and timeouts. They do not
establish current production latency or the frequency of those waits.

## Measurements and proposed acceptance targets

Record monotonic durations for scheduled wakeup, signal/data readiness, guard
checks, durable intent commit, POST start/response, broker update receipt, confirmed
state handling, cancellation and replacement. Record UTC timestamps for correlation.
Keep a correlation identifier, strategy and stage, with bounded local logging and
credential-free fields. Existing durable order intent remains before transmission.

Report p50, p95, maximum, sample count, request counts, timeout/429 counts and
partial-fill cases. Attribute REST time, data readiness and application work
separately. Report scarce live observations as samples until they support percentiles.

Proposed engineering targets, to confirm after baseline collection:

- At least 50% reduction in p95 avoidable application wait on representative
  deterministic replays of the affected paths, with identical decisions and fills.
- In a healthy event-stream replay, p95 event-receipt-to-waiter-wakeup at most
  250 ms. Target confirmed handling within one second when the authoritative
  read completes within 750 ms. Measure broker/network delay separately.
- Reduce QQQ observation's fixed 15-second wait while retaining its existing
  price-change deadline. Request load stays within a documented account budget,
  with cancellation and protective-order reads receiving capacity under UI load.

Use fake transports, a fake clock and synthetic SQLite data for implementation
benchmarks. Following an approved deployment, observe naturally occurring paper
orders through the application's logs. The agent generates no benchmark orders.

## Ordered delivery

1. **BACKEND and QA — measurements.** Establish the baseline with small stage
   timings in the shared transmit path and both execution loops.
2. **BACKEND — persistent HTTP client.** Reuse the client with explicit startup,
   shutdown and test-loop isolation. Resolve headers and recheck routing and paper
   ownership on every request. Retain current uncertain-write reconciliation.
3. **QQQ STRATEGY — quote preparation.** Load the daily symbol map through the
   existing data session and await independent quote subscriptions concurrently.
   Final symbol choice, prices and freshness validation happen at decision time.
4. **BACKEND — order-event notifications.** Add a bounded trader-owned paper
   `trade_updates` listener. Events signal existing readers to reconcile. REST
   remains the source used by the current execution and booking paths.
5. **QQQ STRATEGY — prompt order observation.** Register a waiter before POST,
   handle events arriving before acknowledgement, and retain the working-order
   lookup needed after uncertain writes. Keep observation and repricing deadlines
   separate. Resolve accounting regressions before enabling this consumer.
6. **XSP STRATEGY — prompt executor and stop readback.** Reuse the notification
   interface in the existing executor and broker-stop readback. Preserve quote
   confirmation, stop prices, capped limits and cancellation sequencing.
7. **BACKEND — conditional ledger optimization.** Proceed only if measurements
   show repeated history scans materially delay decisions. Reuse one complete
   snapshot within an unchanged read-only phase, and obtain fresh authoritative
   evidence after writes or fills before any quantity-dependent action.

Tasks 2 and 3 can be developed in separate worktrees after task 1. Task 4 precedes
tasks 5 and 6. Task 7 is a separate measured decision. ARCHITECT owns the interface
and ADR. FRONTEND can supply UI-load scenarios for QA. CODE REVIEWER independently
reviews each exact head. VERSION CONTROL merges after the user's approval, and
SYSTEM MAINTENANCE deploys after separate approval in an allowed window.

## Failure handling and trade safety

The stream carries binary frames for paper trade updates. Validate authentication
and subscription acknowledgements, and handle reconnects, missing events, duplicate
events, reordering, terminal-state regressions and incomplete multi-leg payloads.
Coalesce repeated wakeups by order and bound both memory and REST follow-up work.
On disconnect or queue overflow, reconcile and use the existing polling path.
One trader-owned listener shares the existing process lifecycle. Observer startup
must preserve its current behavior and create no new trading listener.

App-owned events use the `tsys-` identity. Broker-initiated expiration closes pass
through the existing provenance and quantity checks. A stream event alone never
authorizes an order or a position reduction. Register-before-submit plus a
versioned event counter prevents lost wakeups. Confirm cancellation and book fills
that race it before sending a replacement. Use the existing per-position ownership
and serialization rules, and verify concurrency with the kill switch.

The HTTP pool needs explicit limits and shutdown behavior, fresh request headers,
bounded read timeouts and protection against quote/dashboard traffic exhausting
execution capacity. Faster timeouts must preserve the distinction between definite
rejection and an unknown submission outcome.

QA adds regressions for partial fills, multiple broker sweeps, cancel/fill races,
duplicate events, missing events, restart recovery, stale quotes, saturation,
observer mode and the paper lock. Mutation checks remove a critical guard in an
isolated copy and must make its regression test fail.

## Decisions requiring the user

The recommended first implementation is tasks 1 and 2. Later PRs follow their
measurement and safety gates. Merges, deployments, strategy-rule changes and live
database repairs each retain their explicit approval requirement.

If the desired outcome includes more aggressive fill pricing or shorter resting
and retry intervals, QQQ and XSP need explicit policy decisions and replay results.
QQQ's proposed 15:40 staged exit remains a separate pending decision. It addresses
the conflict with broker liquidation timing described in the existing handoff.

ADR-0008 phase 2b and the concurrent Tastytrade-session rerun remain on hold.
PR #67's reviewed accounting fixes are a dependency for changes that accelerate
QQQ booking. They do not block instrumentation or HTTP connection reuse.

## References

HTTPX recommends reusing an async client to benefit from connection pooling.
[HTTPX async documentation](https://www.python-httpx.org/async/)

Alpaca documents paper account order updates, including fills, partial fills,
cancellations and rejections. Integration must validate the multi-leg payloads it
needs through fixtures and authorized application observation.
[Alpaca trade-update documentation](https://docs.alpaca.markets/us/docs/websocket-streaming)

## Claude Code handoff

Start with the source revision and the three planning documents in this branch.
Fetch current main before implementation and reconcile any intervening changes.
Preserve the existing shared-checkout edits and use a new isolated branch for each
implementation PR. Read the project safety checklist before running tests.

Treat targets as proposed acceptance criteria. Establish the baseline first and
report measured improvements against it. Resolve the five PR #67 findings before
accelerating QQQ booking. Preserve the full prior work log from PR #68 when these
README edits are combined. Finalize independent design review and user acceptance
before implementing the proposal.

After each PR, update README current state and dated work-log entry, the applicable
checkboxes in tasks/todo.md, architecture documentation and the regression catalog.
Update ADR status only when its decision and implementation reach the recorded
state. Record exact reviewed, merged and deployed revisions separately.

Tests use no real settings file, blank credentials, fakes and a scratch database.
Service restarts require an explicit yes and an allowed window outside
09:30–17:05 ET. All live interaction is prohibited during 09:45–09:50 ET.
The separate real-money daemon and its directory remain entirely out of scope.
