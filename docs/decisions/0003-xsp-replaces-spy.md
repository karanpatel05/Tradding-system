# ADR-0003: XSP (cash-settled) replaces SPY as the live iron fly

Status: Accepted. Its "SPY stays registered for its history" part is **superseded by
ADR-0013**: the SPY strategy was removed on 2026-12-09, and its data was kept.
Date: 2026-12-03 (merged) · Source: PR #36, with #37, #39, #40 and #41 for the page, reports and backtest

## Context

- The SPY 0DTE iron fly trades physically settled ETF options. Commit 6a9cb1e makes it
  hold surviving legs to expiration.
- At fund-allocated sizes (ADR-0004), an expiry near the money could leave about 1,000
  SPY shares overnight. Each assignment or delivery then has to be reconciled from
  broker evidence that can arrive the next day.
- XSP (Mini-SPX) options are cash-settled and European. A fly held to 4:00 pm settles to
  cash, with no assignment and no share delivery.

## Decision

- **XSP becomes the live fly** (`xsp_iron_fly`). It keeps SPY's rules:
  - 09:45 ET entry, at the money, with 10-point wings;
  - a 1.5× ask stop on each short, with the stub-quote guard;
  - held to settlement;
  - `floor(fund / $5,000)` flies (now $3,000 per fly, 1 below $3,000: 2026-12-22, ADR-0004).

  Surviving legs are booked at intrinsic value against the XSP settlement value. The
  value is read 60 s after the close and retried for 60 min; an unsettled day is booked
  on the next start.
- **SPY is archived** (`spy_iron_fly`, `archived = True`):
  - it never opens a new fly and can't be started;
  - boot moves it to `exiting` until its unfinished sessions are booked from broker
    evidence;
  - its history stays visible.
- Both flies share the `iron_fly` package. Physical-delivery code is gated on the
  underlying, and the settings keep the `XSP_FLY_*` names.
- XSP ticks are $0.01 below $3.00 and $0.05 from $3.00. Multi-leg entry limits stay in
  pennies, because a penny XSP combo filled on Alpaca paper.

## Consequences

- The app's settlement value is approximate: a post-close print or the daily close, not
  the official PM settlement. This affects only the booked P&L; Alpaca does the real
  cash settlement.
- XSP quotes can be wide, so XSP stop closes are always capped limits, never market
  orders (see ADR-0006).
- SPY code stays until its leftovers are finished. Removing it needs a design.
- A long wing that nobody bids for during an entry unwind is booked at $0 and left to
  expire.

## Where in the code

- `backend/app/strategies/iron_fly/`: `strategy.py` (`XspIronFlyStrategy`,
  `SpyIronFlyStrategy`), `params.py` (`for_xsp`), `runner.py` (settlement),
  `feed.py` (settlement value);
- `broker/ledger.py`: cash-settled roots are dropped at expiry;
- `strategies/registry.py`: `_stop_relisted_xsp_once`.
