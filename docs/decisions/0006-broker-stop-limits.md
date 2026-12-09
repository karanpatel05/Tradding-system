# ADR-0006: Broker-side stop-limits for iron fly short legs

Status: Accepted. SPY: PR #30, merged 2026-12-02; **SPY was removed by ADR-0013**, so only the
XSP half is live. XSP: PR #43, merged 2026-12-03 as
0886a5e, approved by the user. **ADR-0011 amends the app's XSP stop close**
(2026-12-08: fresh mid every second, no cap). The broker stop-limit prices here are
unchanged.
Source: PR #30, PR #43

## Context

The fly's 1.5× stop on each short leg ran only inside the app. If the app, its quote
feed or the machine stalled, a short had no stop resting at the broker. A stop sitting
at the broker protects the leg while the app is blind. Two risks come with it:

- a stub offer (for example a 9.99 ask) could trigger it and fill it at a silly price;
- the app and the broker could both close the same leg.

## Decision

**Common to both flies:**

- As soon as the entry fills, each short gets an Alpaca `buy_to_close` **stop-limit**
  DAY order:
  - trigger = stop − $0.10 (`XSP_FLY_BROKER_STOP_OFFSET`);
  - limit = the app's own capped stop-close price: stop + max($0.30, 10% of the stop).
- The app reads it back every 5 s and books fills at Alpaca's price.
- **Stub-offer guard:** if the short's quote near the trigger turns one-sided or too
  wide, the app cancels the broker stop and its own guarded stop takes over. The broker
  stop is placed again after 3 s of healthy quotes. A missing or stale quote does not
  pause the broker stop.
- **One closer at a time:** every app close cancels the broker stop first, with the
  cancel confirmed. This covers the backstop, the flattens and the kill switch.
- A restart keeps resting stops and books fills that landed while the app was down.
- Backtests and replays keep broker stops off.

**SPY (#30):**

- A skipped stop is closed with a **market** `buy_to_close`
  (`XSP_FLY_STOP_CLOSE_MARKET`), but only into a sane book; on a stubby quote it falls
  back to the capped limit.
- A skipped stop means the ask is at or over the stop on a fresh quote, confirmed 1 s
  later, while the broker stop has not filled.

**XSP (#43):**

- Uses the same machinery, with `XSP_FLY_BROKER_STOPS` on by default.
- `stop_close_market` is **always False for XSP**, whatever the settings say. A skipped,
  rejected or gapped stop is closed with the app's capped, stepped **limit**, never a
  market order, because XSP quotes can be wide.
- Prices are on the XSP tick: trigger rounded down, and a limit that never exceeds the
  app's cap.
- An unknown placement does not halt. The app adopts the order by client id or by its
  body. If it is still unknown after 30 s, the app places it again.
- Before its first close of a leg that has had a broker stop, the app reads Alpaca's
  actual position, so it never closes a leg twice.

## Consequences

- Before #43, XSP had no broker stops, only the app's guarded capped-limit stop. XSP
  broker stops go live at the first 09:45 entry after the service restarts on a main
  that includes 0886a5e.
- An XSP gap past the cap can leave a leg open until the capped limit fills. The user
  accepted this rather than sending market orders on XSP.
- The real-API path is unit-tested only. On the first live day, check that Alpaca
  accepts the XSP stop-limit order body.
- Alpaca doesn't document what triggers option stops (trades or quotes).

## Where in the code

- `backend/app/strategies/iron_fly/runner.py` and `params.py`;
- `broker/orders.py` (`submit_option_order` with `stop_limit` and `market`);
- `tests/test_xsp_broker_stops.py`. (`tests/test_spy_broker_stops.py` was removed with the
  SPY fly in #116, ADR-0013; its history is in `docs/process/testing.md`, #119.)
