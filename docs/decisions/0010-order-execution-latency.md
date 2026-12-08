# ADR-0010 — Reduce avoidable order-execution latency

Status — Proposed, pending user review.
Date — 2026-12-07.
Owner — ARCHITECT.
Source — `origin/main` at `193402b`.

## Context

Each Alpaca request currently constructs a new HTTP client. QQQ combines fill
observation and repricing in a 15-second loop and obtains its option quotes
sequentially. XSP polls executor state every 0.5 seconds and resting broker stops
every five seconds. Ledger reads may repeat complete paginated history scans.
These are code-derived latency candidates. Production timings remain unmeasured.

## Proposed decision

1. Establish stage timings and request counts before optimizing.
2. Manage a reusable async Alpaca client through an explicit event-loop lifecycle,
   retaining request-time credentials, paper locking and uncertain-write behavior.
3. Use bounded parallel quote preparation through the existing data session.
4. Add a single trader-owned paper order-update listener as a wakeup mechanism for
   existing authoritative reconciliation. Keep repricing deadlines independently
   enforced by each strategy.
5. Preserve durable intent before submission, confirmed cancellation before
   replacement, current price/quote guards and single-trader ownership.
6. Optimize ledger scans only where measurement establishes a material cost and
   fresh position evidence remains available before quantity-dependent actions.

## Consequences

Connection reuse and earlier order observation can reduce application overhead.
Actual fill time still depends on quotes, limit policy, liquidity and the broker.
The event consumer adds lifecycle and recovery cases. It requires tests for
duplicates, reordering, missed events, overflow, partial fills and disconnects.
REST reconciliation and polling provide recovery when notification delivery fails.

Each strategy's schedule, price aggressiveness and retry/resting policy continue
to require explicit user decisions. QQQ option B and ADR-0008 phase 2b retain their
existing approval and evidence requirements. Multi-leg message completeness must
be validated before using stream notifications in a strategy consumer.

## Delivery and verification

The [plan](../../tasks/plan.md) defines proposed targets, evidence and ownership.
The [task checklist](../../tasks/todo.md) defines dependencies and acceptance criteria.
All runtime changes follow separate tests, CI, independent review, user merge
approval and approved deployment outside the protected service windows.
