# QQQ order recovery paths (PR #154)

Rules (the PM, 2026-12-16):
1. A lookup **error** is never treated as **missing**.
2. Cancels and ledger reads always happen before any early return.
3. When the state is unsure, the day stays managed (`entering` for an entry, the close re-checked) and an alert fires.

"Reply lost" means the submit's reply never came back. The order may have landed under its
client ref. "Lookup" is `order_by_ref` on that ref. Each row is one parametrized case in
`backend/tests/test_qqq_recovery_table.py`.

## Entry: a submit whose reply was lost

| Row | Reply | Lookup | Paused | Deadline | Required action |
| --- | --- | --- | --- | --- | --- |
| E1 | lost | found, filled | yes | – | The order is handed back as transmitted. It is booked filled and the day goes `open` (managed to the close). No new order. |
| E2 | lost | found, resting | yes | – | Handed back, then the paused branch cancels it (confirmed). Fills are booked; with none, the day is `skipped` (paused). No new order. |
| E3 | lost | missing | yes | – | Nothing landed: the day is `skipped` (paused). No order is sent. |
| E4 | lost | error | yes | – | `cancel_unconfirmed`, `unresolved_ref` saved, the day stays `entering`, "state UNKNOWN" alert. Recovery (R rows) then decides. |
| E5 | lost | found, filled | no | yes | Handed back at the deadline, booked filled, the day goes `open`. |
| E6 | lost | found, resting | no | yes | Handed back at the deadline and cancelled there (confirmed). The day is `skipped` (`unfilled_by_deadline`). |
| E7 | lost | missing | no | yes | Nothing landed: rejected, so the day is `skipped`. No second order. |
| E8 | lost | error | no | yes | `cancel_unconfirmed`, `unresolved_ref` saved, the day stays `entering`, alert. |

## Entry: the reply was received (an order id is known)

| Row | Reply | Cancel result | Paused | Deadline | Required action |
| --- | --- | --- | --- | --- | --- |
| E9 | ok | confirmed | yes | – | Its fills are booked (`open` with the filled quantity), or the day is `skipped` (paused). |
| E10 | ok | unconfirmed | yes | – | `cancel_unconfirmed` with `working_order_id`, the day stays `entering`, "cancel NOT confirmed" alert. |
| E11 | ok | confirmed | no | yes (15:00) | Its fills are booked, or the day is `skipped` (`unfilled_by_deadline`). |
| E12 | ok | unconfirmed | no | yes (15:00) | `cancel_unconfirmed`, the day stays `entering`, alert. |

## Recovery of an `entering` day (`_resolve_interrupted_entry`)

| Row | Known orders (listed + saved id) | Ref lookup | Ledger | Required action |
| --- | --- | --- | --- | --- |
| R1 | cancel confirmed | – | 0 | **First** cancel every known order, then settle: `skipped`. |
| R2 | cancel **unconfirmed** | – | – | Stay `entering`, retry. One alert at the final close. |
| R3 | none listed (stale) but the saved id rests | – | 0 | The saved id is cancelled (confirmed), then the day settles `skipped`. |
| R4 | confirmed | found, resting | 0 | Cancel it (confirmed), then the day settles `skipped`. |
| R5 | confirmed | found, filled | full | The day settles `open` and is closed at 15:50. |
| R6 | confirmed | missing | 0 | It never landed: the day settles `skipped`. |
| R7 | confirmed | **error** | **full** | Nothing more can fill: the day settles `open` and is closed at 15:50. |
| R8 | confirmed | **error** | 0 | Stay `entering`, retry. The journal is written at most once a minute. One alert, only from the final close. |
| R8b | confirmed | **error** | **partial** (1 of 2) | The held contracts are real exposure: settle them `open` (alert "1 of 2 … settled"). Keep `unresolved_ref`; they get the 15:50 close, the pin checks and the booking. |
| R8c | – (`open`, ref kept) | later found, filled 2 | 2 | At most once a minute: cancel (confirmed), then fold the extra spread into the open leg records at its fill prices (`open_qty`/`entry_quantity` 2). Clear the ref. |
| R10 | confirmed | found, cancel **unconfirmed** | – | Stay `entering` (it may still fill). Never settle. |
| R9 | – (16:04 via the watcher, 16:05 via `step`) | – | 0 | **Only if nothing was ever held** (no fill on the entry order, never seen in the ledger, no Alpaca liquidation fill): `skipped`. Otherwise `error` plus an alert "held during the day and flat now, P&L unknown". |

## Close: a close submit whose reply was lost (no `paused` for closes)

| Row | Reply | Lookup | Required action |
| --- | --- | --- | --- |
| C1 | lost | found, filled | Handed back; the close is booked and the day is `closed`. One close order. Found filled later, in `_close`'s ref check: booked at **its** fill prices (`net_fill_price` / `leg_fill_prices`), never an unpriced "already flat". |
| C2 | lost | found, resting | Handed back and managed like any resting close (working at the deadline, then the last resort replaces it). **Never two close orders resting at once.** |
| C3 | lost | missing | Nothing landed: rejected, and the close is re-attempted, so the day is closed. Never two resting. (Rejection rules apply: the 429s that preceded "missing" count toward `CLOSE_MAX_REJECTS`, and the alert reads "REJECTED".) |
| C4 | lost | **error** | `unknown_state`: `close_unresolved_ref` saved (with the last-resort marker), a "state UNKNOWN" alert, and **no second close** while it is unknown. Each later attempt resolves it first, backing off `reprice_seconds` (lookups at the watcher's cadence). `do_final_close` does not add "left working" for an unknown close. A fill an earlier re-price already got is booked at its own price. |
| C5 | lost, the close **rests and is listed** | **error** | The ref is resolved **first**, by the tagged `client_order_id` in the working-order listing: found, so it is cancelled (confirmed) and the next close is sent. With no match, **nothing is cancelled** while it stays unknown; a close keeps working and no new close is sent. |
| C2b | lost | found, cancel **unconfirmed** | No new close until the cancel is confirmed. |
| C6 | a re-price replacement close, reply lost | error | `unknown_state` (never `rejected_on_reprice`), with `unresolved_ref`. |

## Pause, kill and restart while a ref is unresolved

| Row | Event | Required action |
| --- | --- | --- |
| P1 | Pause/Stop with `close_unresolved_ref` set | The day is `open`/`closing`, so it is unfinished: the worker keeps managing (#154). Pause never blocks or cancels a close; the ref is resolved before any new close. |
| P2 | Kill switch | `kill_all` cancels the worker; `flatten_all` cancels the app's open orders, the unresolved close included, and flattens at market. A ref left over is cleared by the next start's ref check (`missing`/`found`). |
| P3 | Restart with `close_unresolved_ref` or `entry_order.unresolved_ref` saved | The refs persist in `data`: the next `_close` resolves the close ref first; recovery (R rows) or the fold (R8c) resolves the entry ref. |
