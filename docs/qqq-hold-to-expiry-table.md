# QQQ hold to expiry (ADR-0022), PR A: the state table

This table is built before the code. Each row gets one test, labelled with the row id. Scope is
PR A, the hold-to-expiry core. PR B is close hardening when the setting is off (C1–C8, K1, the
close half of E16, M10). PR C is the §8 share-liquidation booking (with BACKEND's ledger part).
The kill switch is untouched in A.

## Decisions taken for A (agreed with ARCHITECT, 2026-12-17)

- **Setting:** `qqq_spread_hold_to_expiry` (env `QQQ_SPREAD_HOLD_TO_EXPIRY`), `True` in config.
  `QqqSpreadParams.hold_to_expiry` defaults to `False` in the dataclass, and production reads
  config through `from_settings`. The test helpers therefore keep the old close path by default
  (ADR §6), and only explicit hold tests and the production runner hold. A restart is needed
  for a change to apply, so there is no same-day revert.
- **Watch start:** a constant, `plan.close − 16 min`. That is 15:44, or 12:44 on a half day.
  It is derived from `plan.close` and never hard-coded.
- **Moneyness:** the close of the minute bar starting at `plan.close − 1 min` (15:59 / 12:59),
  read with `feed.minute_bars`. If that bar is missing, the runner falls back to `feed.spot()`
  and logs that it did. This applies on the hold path only; with the setting off, #152's
  spot-based check is unchanged.
- **Pin band:** `pin_band` = $0.15 (setting `qqq_spread_pin_band`, validated to 0–1). The day
  is a pin when the close is strictly between the strikes, or within the band of either strike.
  The live 15:55 and 15:59 pin-risk alerts stay strictly-between on spot, unchanged.
- **Status:** every held kind ends in `expiry_pending`, with `data.held_to_expiry.kind` ∈
  {`otm`, `itm`, `pin`, `one_leg`} (`one_leg`: H5, a short leg Alpaca closed alone with the
  long out of the money).
  - The provisional figure comes from one store function: OTM exits at 0 for both legs, ITM at
    the width for the short leg and 0 for the long.
  - Fees match the reconciler's worthless-expiry fees, so the morning result is `confirmed`
    with an adjustment of 0.
  - `held_expected_pnl` equals the provisional figure for OTM and ITM, and is `None` for a pin.
- **Late broker close (§10D):** while the ledger still holds the spread and the account shows
  (0,0) twice (`FLAT_CONFIRM_DELAY`), the runner first looks for Alpaca liquidation fills with
  `filled_at` at or after the watch start. If there are any, it books them as a broker close.
  Only otherwise is the day held.

## Rows

| Row | Before | Event | Required action | After |
| --- | --- | --- | --- | --- |
| H1 | open, hold on | the normal day, up to the watch start | sleep to `close − 16 min` (not to 15:50); entry-side U re-checks as in #154 | open; **no close order, ever** |
| H2 | open | each watch pass, from the watch start to 16:04 | pin check, then the ledger-drop booking (`_book_broker_liquidation`), then sleep `reprice_seconds`; transient errors stay quiet (watcher back-off, one alert) | open; no close order, no last-resort note |
| H3 | open | Alpaca liquidates the whole spread (both legs) | book Alpaca's fills at Alpaca's prices | `closed` (broker liquidation) the same day; no 16:04 alert |
| H4 | open, qty N | Alpaca liquidates k < N spreads | book k; classify the remaining N − k at 16:04 (H6–H10) | `expiry_pending` for N − k, base = the booked part |
| H5 | open | Alpaca closes the short leg only | the existing #56 path (the reconciler books the leg); in hold mode this is a normal outcome: an **info** reason and alert ("short leg closed by Alpaca; long left to expire, booked by the reconciler"), not an error. Exception: if the long is ITM at the 15:59 close (it would be exercised into shares), alert like a pin (H8) | reconciler-eligible and awaiting, as today; no false "still open" alarm |
| H6 | ledger = account = (q,q) at 16:04 | the 15:59 close puts both legs OTM | provisional +credit, less fees | `expiry_pending`, kind `otm`; info alert "expired worthless (provisional)" |
| H7 | same | both legs ITM | provisional max loss (#131) | `expiry_pending`, kind `itm`; info alert |
| H8 | same | the close is strictly between the strikes | no provisional figure; a clear alert: shares expected tomorrow, they need manual booking or attention until §8 ships, XSP buying power | `expiry_pending`, kind `pin` |
| H9 | same | the close is within `pin_band` of a strike, on either side | as H8 | kind `pin` |
| H10 | same | the 15:59 bar is missing: fall back to spot (logged). Both missing: kind `pin`, reason "moneyness unknown" | no figure; an alert | kind `pin` |
| H11 | ledger (q,q), account (0,0) twice | at 16:04 (§10D) | liquidation fills since the watch start → book a broker close; none → held, classified as H6–H10 | `closed`, or `expiry_pending` by kind |
| H12 | any other ledger/account mismatch | at 16:04 | the existing error path | `error` (AFTER_CLOSE) plus an alert, as today |
| H13 | open, Pause or Stop | manage-only | the watch pass and the 16:04 classification; no close order | `expiry_pending`; the worker returns and the strategy is `stopped` |
| H14 | open | restart before 16:04 / the same day after 16:04 / the next day | resume the watch / classify once at the next step / the existing stale path (unchanged) | as H6–H12 / unchanged |
| H15 | a half day | – | watch from 12:44, the 12:59 bar, classify at 13:04 | as H6–H12 |
| H16 | hold **off** | 15:50 | the old 15:50 / 15:55 close, byte for byte (every existing close test runs with the setting off) | as main |
| H17 | a `shares_open` QQQ session or app-attributed QQQ shares exist | the next entry signal (§9) | one alert per day naming the lot (persisted, so it survives restarts); enter as usual | unchanged entry |
| H18 | the same | each session morning (§10A) | one alert per day per lot, from the always-on reconciler loop, persisted; the API's `delivered_shares` banner field | – |
| H19 | entering, after the close | the after-close check still failing past midnight (CODE REVIEWER) | the next day's start or step retries it; never stuck `entering` | settled by R9 / R9b |
| H20 | – | tests only (CODE REVIEWER's D03, D04, D06) | pin them | – |

## The kill switch on a held day (PM, 2026-12-17; BACKEND ships the code with or before A)

| Row | Before | Event | Required action | After |
| --- | --- | --- | --- | --- |
| KH1 | open, 15:44–16:00 | Kill | `flatten_all` closes the spread at market (unchanged; ADR §10E) | the existing kill path |
| KH2 | open, 16:00–16:04 (expired, not yet classified) | Kill | BACKEND: `flatten_all` defers today's expired 0DTE QQQ legs (sends nothing for them) | the runner's 16:04 step classifies the day as H6–H12 |
| KH3 | `expiry_pending` (after 16:04, before the morning booking) | Kill | BACKEND: `close_open_trades` never closes these legs unpriced; they stay open for the reconciler | booked the next morning as H6–H8 |
| KH4 | `shares_open` | Kill | **the user's decision:** Kill sells the delivered shares at market (the one exception to "never trades shares"). The app books that tagged sale against the lot: PR C writes `stock_fills` with `source: "kill_switch"`; the ledger already counts the tagged sale, so it never subtracts it twice | `settled` (PR C) |

## Out of A (flagged to the PM)

- **Kill switch after 16:00 on a held day:** ARCHITECT says this must merge with or before A, because A turns hold on by default; it is routed to the PM for BACKEND. `flatten_all` doesn't defer while the row is still
  `open` (16:00–16:04). Also, `close_open_trades` closes the leg records of an
  `expiry_pending` day unpriced, so the reconciler can't book that day. Both are shared kill
  code that BACKEND owns.
- **Kill with `shares_open`:** decided (KH4): the kill sells the shares; PR C books the sale.
- **A missed 16:04 classified on the next start:** this stays on the existing stale path
  (an error plus an alarm).
