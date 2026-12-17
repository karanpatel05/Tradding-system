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
| R8 | confirmed | **error** | not full | Stay `entering`, retry. One alert at the final close. |
| R9 | – (16:04) | – | 0 | `skipped` (unresolved, nothing held). No "still open after the close" alarm. |

## Close: a close submit whose reply was lost (no `paused` for closes)

| Row | Reply | Lookup | Required action |
| --- | --- | --- | --- |
| C1 | lost | found, filled | Handed back; the close is booked and the day is `closed`. One close order. |
| C2 | lost | found, resting | Handed back and managed like any resting close (working at the deadline, then the last resort replaces it). **Never two close orders resting at once.** |
| C3 | lost | missing | Nothing landed: rejected, and the close is re-attempted, so the day is closed. Never two resting. |
| C4 | lost | **error** | `unknown_state`: `close_unresolved_ref` saved, a "state UNKNOWN" alert, and **no second close** while it is unknown. Each later attempt resolves it first, backing off `reprice_seconds`. |
