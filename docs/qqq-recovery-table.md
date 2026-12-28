<!-- #154-core implements the entry and recovery rows below (E1-E16 entry side, E8b,
R1-R12, R9c, R11b) and leaves the close path identical to main (d6c8e12, after #159).
Tests: one case per row in backend/tests/test_qqq_recovery_table.py (ids = row ids; "p" =
the variant with a partial fill). The C and K rows, and the full I7 (a close for what is
held while an entry cancel is unconfirmed), are the ADR-0022 build. Source: ARCHITECT's
final note, 2026-12-17. -->

# QQQ order recovery: one state machine (ARCHITECT, 2026-12-16, for #154) — FINAL

For QQQ LIVE (implements one parametrized test per row), CODE REVIEWER (reviews against this
table) and the PM. It replaces `docs/qqq-recovery-table.md` in #154 at c92c925. The rows there
are kept as test ids where they still apply (E1–E12, R1–R9, C1–C4), and new rows are added.

## Why six rounds kept opening gaps

The recovery code decides from **order lookups** (filled / resting / missing / error) and
treats each path separately. Two facts the paths kept re-deriving belong in one place:

1. **What the strategy holds** comes only from the app ledger (its tagged fills), never from
   a lookup.
2. **Whether something may still change it** is the set of orders whose state isn't known to
   be terminal.

So the machine has two state variables, not one status per path.

## State

- **`held`** = the ledger's quantity per leg for this session: `0`, `partial` (0 < held <
  target, or legs unequal) or `full`. Read before any decision (rule I2).
- **`U`** = the set of **unsettled orders** for this session: every order id or client ref
  that was sent and isn't known terminal. An order leaves `U` only on a confirmed terminal
  status (filled, cancelled, expired, rejected) or a confirmed "missing" lookup (404 on its
  ref). A lost reply, a lookup **error** or an unconfirmed cancel keeps it in `U`. Persisted
  in the session row (`data.unsettled`), each entry with its side (`entry` / `close`) and its
  last known state. **An order's ref is saved in `U` before its POST** (the order-store
  intent ref, `broker.new_ref`), so a stop, kill or crash during the POST or `_send`'s
  backoff never loses it (P5). **`U` is also refreshed from the open-orders listing:** a listed order
  whose `client_order_id` matches a ref in `U` resolves that ref (state resting, its id now
  known), even while the ref lookup itself errors. (Scope: **#154-core** for entry orders;
  the ADR-0022 build applies the same refresh to close orders.)
- **The phase** from the clock: `entry window` (signal to the entry deadline), `holding`,
  `close window` (15:50–16:00, hold=false only), `after the close` (from 16:00, when every DAY
  order is terminal at Alpaca by definition).
- **`paused`**: Pause/Stop has set the strategy to `exiting` (#154).

## Invariants (every row must satisfy all ten)

- **I1. Error ≠ missing.** A lookup error leaves the order in `U`; only a confirmed missing
  removes it.
- **I2. The ledger first.** Every decision reads `held` (and refreshes `U` by looking up its
  members) before any early return.
- **I3. Never cancel without a replacement or confirmed flat.** A resting close is cancelled
  only in the same step that sends its replacement (cancel → confirm → send), or when
  `held = 0`. A step that can't send a replacement (for example a close ref in `U` with an
  unknown state) leaves the resting close alone.
- **I4. Never two closes that could both fill.** No new close is sent while a **close** order
  is in `U`. (This and I3 together: with an unknown close in `U`, keep the known resting
  close, send nothing new, alert, retry.)
- **I5. A partial is always managed.** `held > 0` after the entry window (or when paused)
  means the day is `open` for that quantity and goes through the normal close or hold path,
  whatever `U` says. Entry orders still in `U` are kept being cancelled by ref; a late fill
  grows `held`, and the close uses the ledger's quantity at the time it is sent.
- **I6. Never book "flat" or "skipped" without evidence.** `skipped` needs `held = 0` **and**
  `U` empty. After the close with `U` non-empty, each ref in `U` and the day's activities are
  looked up first: any fill is R10; skip only when none is found; if the lookups still
  error, mark `error` and alert, never skip. `closed` needs `held = 0` with the close fills
  booked: if the ledger is 0 but no close fill is booked yet, the fills are fetched for each
  close in `U` (by ref) or from Alpaca's activities, and booked with their prices. A
  broker-originated fill is booked as a broker close (#51). Never "already flat" with no P&L.

- **I7. No entry order left in `U` at a close or at 16:00 without an alert.** (#154-core: the
  cancel-confirm and the alert, entry side; the ADR-0022 build: the follow-up close.)
  **#154-core exception (decided 2026-12-17, ARCHITECT):** after #159, `main`'s `_close`
  cancels every listed order on the legs and blocks the close (`close_blocked`) while any
  cancel is unconfirmed (C11). So in #154-core an entry order in `U` whose cancel is still
  unconfirmed at 15:50 blocks the 15:50 close: the held spread goes to expiry, with
  `close_blocked` and I7 alerts. That is accepted (rare: a cancel stuck for 50+ minutes; the
  outcome is the user's chosen hold-to-expiry rule; it keeps `_close` byte-identical). The
  ADR-0022 build implements I7 in full (close for `held`, the entry side owning entry
  orders in `U`). Before the
  first close is sent, every entry order in `U` is cancel-confirmed. If one can't be
  confirmed, the close is sent for `held` and the entry order is re-checked at each close
  step; a fill that grows `held` after a close was sent or filled gets a follow-up close for
  the extra, and an alert (E16). The **step loop** runs the entry re-check immediately
  **before** it calls `do_final_close` (entry-side code; the close functions themselves are
  untouched, no exception to the byte-identical rule), so the close never sends one quantity
  and books another. A manage-only
  (paused) worker keeps running until the after-close check has run, while any entry order
  is in `U`.

- **I8 (from QQQ LIVE's rounds).** Never two opening orders in a day; a found-filled order is
  booked at its **own** fill prices; a day that traded and is now flat with no booked
  close fills is `error` + an alert (part of I6). Each tranche is booked at **its own price**,
  backed out per order from Alpaca's cumulative averages, not the order's running average;
  a spread booked at the limit (no fill read yet) is re-priced once its fill is read; new
  fills grow the position at their own prices.
- **I9.** Pause never blocks or cancels a close.
- **I10.** Every retry backs off (no tight loop), and each condition alerts once (the final-
  close alert once per day). A broker outage during the open day's re-check logs, then alerts
  once after 3 minutes; one alert per unknown ref at the deadline and after the close.

The `P` rows in QQQ LIVE's table (Pause / Kill / restart) keep their ids and belong to
**#154-core**, except a Kill with a close in `U` (K1, the ADR-0022 build).

## Transitions

Columns: the state before, the event, the required action, the state after. "Alert" is one
alert per session per issue.

### Entry (an entry order exists or may exist): scope **#154-core** (all E rows; E16's close-side half is the ADR-0022 build)

| Row | Before | Event | Action | After |
| --- | --- | --- | --- | --- |
| E1 | entering, paused | reply lost; lookup filled | book the fills | `open` (full or partial), managed (I5) |
| E2 | entering, paused | reply lost; lookup resting | cancel → confirm; book any fills | `held>0` → `open` (I5); else `skipped` (paused) |
| E3 | entering, paused | reply lost; lookup missing | remove from `U` | `held=0`, `U` empty → `skipped` (paused) |
| E4 | entering, paused | reply lost; lookup error | keep in `U`; try cancel by ref (if that errors too: stays in `U`, back off, alert once); alert | `held>0` → `open` (I5); else stay `entering` (R rows) |
| E5 | entering | deadline; reply lost; lookup filled | book | `open` |
| E6 | entering | deadline; reply lost; lookup resting | cancel → confirm; book any fills | `open` if `held>0`, else `skipped` (`unfilled_by_deadline`) |
| E7 | entering | deadline; reply lost; lookup missing | remove from `U`; **no second order** | `held=0` → `skipped` |
| E8 | entering | deadline; reply lost; lookup error | keep in `U`; try cancel by ref (if that errors too: stays in `U`, back off, alert once); alert | `held>0` → `open` (I5); else stay `entering` |
| **E8b** (adversarial review) | entering, r1's ref in `U` | a same-ref resend is **rejected** (not a 429: routing blocked, observer, 403/422) | a rejection of the resend is no evidence about r1: **r1 stays in `U`** (I1) | `held>0` → `open` (I5); else stay `entering` |
| E9 | entering, paused | reply ok; cancel confirmed | book fills | `open` if `held>0`, else `skipped` (paused) |
| E10 | entering, paused | reply ok; cancel unconfirmed | keep in `U`; alert | `held>0` → `open` (I5); else stay `entering` |
| E11 | entering | deadline; reply ok; cancel confirmed | book fills | `open` if `held>0`, else `skipped` |
| E12 | entering | deadline; reply ok; cancel unconfirmed | keep in `U`; alert | `held>0` → `open` (I5); else stay `entering` |
| **E13** (new; CODE REVIEWER's #2) | entering | lookup error **and the ledger shows a partial** | keep the order in `U` and keep cancelling it | **`open` with the partial**, managed to the close/hold; never stuck `entering` |
| **E14** (new) | open (partial), entry order in `U` | a late fill on it | book it; `held` grows | `open`; the close sends the ledger's quantity |
| **E15** (new) | entering, paused | an opening send is due | **never transmit** (#154) | as the rows above |
| **E16** (new; CODE REVIEWER) | open (via I5), an entry order still in `U` | the day turns `open`, and every step until 16:00 | **#154-core, entry side only (the close path stays byte-identical to `main`):** at the move to `open`, cancel-confirm every entry order in `U`; if one can't be confirmed, alert (I7) and keep retrying the cancel by ref from the entry side at each step until 16:00. **ADR-0022 build:** the close-side half: a fill that grows `held` after a close was sent gets a follow-up close for the extra, plus an alert | `open` / `closing` |

### Recovery of an `entering` day (startup or a retry): scope **#154-core** (R1–R10, R9b)

| Row | `U` (after cancelling every known order first) | Ref lookup | `held` | Action / after |
| --- | --- | --- | --- | --- |
| R1 | all cancels confirmed | – | 0 | `skipped` |
| R2 | a cancel unconfirmed | – | 0 | stay `entering`; retry; alert once, plus #154's final-close alert at 15:50 |
| R3 | stale list, the saved id rests | – | 0 | cancel it → confirmed → `skipped` |
| R4 | confirmed | resting | 0 | cancel → confirmed → `skipped` |
| R5 | confirmed | filled | full | `open`, managed |
| R6 | confirmed | missing | 0 | `skipped` |
| R7 | confirmed | error | full | `open`, managed (nothing more can fill a full spread) |
| R8 | confirmed | error | **partial** | **`open` with the partial (I5)**, the ref kept in `U` (replaces "stay entering") |
| R8b | confirmed | error | 0 | stay `entering`; retry; alert once, plus #154's final-close alert at 15:50 |
| R9 | `U` empty | – | 0, after the close | `skipped` (every DAY order is terminal) |
| R9b (new) | `U` non-empty | each ref and the day's activities looked up | 0, after the close | a fill found → R10; none → `skipped`; lookups still erroring → `error` + alert, never `skipped` (I6) |
| **R10** (new; should-fix) | – | – | partial, **then liquidated by Alpaca** | book Alpaca's fills as a broker close (#51): `closed` with P&L; never `skipped` |
| **R11** (adversarial review) | – | a found or known order shows fills | 0 (killed, or liquidated while `entering`) | the fills (`filled_qty`, `entry_order.filled`) are carried into the settle: anything ever filled with `held=0` → R10 (broker close, booked) or `error` + alert; never a quiet `skipped` (I6, I8) |
| R11b (QQQ LIVE's re-check) | – | part of the fills were liquidated by Alpaca, the rest closed elsewhere | 0 | book Alpaca's part (R10) and mark the day `error` + alert for the rest; never "closed, already flat" with part of the P&L |
| R9c (accepted departure) | a ref still unreadable after the close | Alpaca liquidation fills exist | 0 | `error` + alert, not an R10 booking: the entry's own prices can't be read, so a booking would be a guess (safe under I6) |
| **R12** (adversarial review) | – | a stale `entering` row seen on a later start | – | routed through R9b (look up `U` and the activities); never a quiet `closed` (I6). Legs still held: recorded at their own fills, dated to their own day, when Alpaca's fills are exactly what is held, or Alpaca's own close explains the difference (its part is then booked at its price); otherwise only the "legs still held" error |

### Close (hold=false, the 15:50/15:55 path; and any close the runner sends): scope **ADR-0022 build** (#154-core leaves the close path as on `main`)

| Row | Before | Event | Action | After |
| --- | --- | --- | --- | --- |
| C1 | closing | reply lost; lookup filled | book the close fills | `closed` (I6) |
| C2 | closing | reply lost; lookup resting | it is the resting close; manage it | `closing`; never two closes (I4) |
| C3 | closing | reply lost; lookup missing | remove from `U`; send the close again | `closing` |
| C4 | closing | reply lost; lookup error | keep in `U`; **send no new close** (I4); alert; retry with backoff | `closing` |
| **C5** (new; CODE REVIEWER's #1, the regression) | closing; one close in `U` whose ref lookup errors **but the open-orders listing shows it** | the 15:55 last resort is due | the listing resolves the ref (resting, id known), so this is **C2**: manage it as the resting close (replace by cancel → confirm → send). I3 applies only to a close that is truly unlisted and unknown: then cancel nothing, send nothing new, alert, retry | `closing` |
| **C6** (new; should-fix) | closing | the ledger shows 0 but no close fill is booked | fetch the fills for each close in `U` by ref, or from activities; book them | `closed` with P&L (I6); if none found, stay `closing` and alert, never "already flat" |
| C7 | closing | a reprice is due, no unknown close in `U` | cancel → confirm → send the new close in the same step | `closing` |
| C8 | any | after the close, `held>0` | the 16:04 path (#152; ADR-0022 when hold=true) | per that path |

**More close rows from the #154 adversarial review (ADR-0022 build).** QQQ LIVE confirmed
on 2026-12-17 that **C9, C11, C12 and C14 are already on `main`** (C9 reproduced on a copy of
631a316: 300 alerts in 300 steps at 15:50, plus C14's false "left working" alert). They are live
behaviour today, not #154 regressions. C9 becomes its own small fix now (the PM).

| Row | Finding | Required |
| --- | --- | --- |
| C9 | a residual leg (ledger 1,1 vs account 1,0) makes `_watch_once` loop with no sleep, alerting each pass (5,000 alerts in a probe) | back off and alert once (I10). **If `main` has it too, it's a live bug: a separate small fix now, not ADR-0022** |
| C10 | the watcher's ledger-drop branch books a lost close at `last_limit`, not its fill price, and leaves `close_unresolved_ref` set | book at the fill prices; clear the ref (I8, C6) |
| C11 | `_close` ignores `cancel_confirmed`'s result for listed closes and sends a new close anyway | no new close until the cancel is confirmed (I3, I4). Check `main` too |
| C12 | the last resort can start at 15:50 after one rejected close: ~54 cancel/replace orders at the same limit by 15:52 | replace only on a limit change; back off (I10) |
| C13 | a resolved lost close's order id is never recorded in `closes[*].order_ids` | record it, so the expiry evidence isn't ambiguous |
| C14 | a residual short-only after a liquidation zeroes `open_qty` with no price and raises a false "left working" alert | book the residual from the evidence; no false alert. Check `main` too |
| C15 | the ledger holds more than `open_qty` at the close (an unfolded late entry fill): the close sends all of it but books only `open_qty` | fold first; book what was sent (E16's close half, I7) |

### Kill switch: scope **ADR-0022 build**

| Row | Before | Event | Action | After |
| --- | --- | --- | --- | --- |
| K1 (new; CODE REVIEWER) | a close (known or unknown) in `U` | Kill | `kill_all` cancels the worker; `flatten_all` cancels the app's **listed** orders, then closes the ledger quantity at market (intentionally marketable, ADR-0022). An **unlisted** unknown close can still fill afterwards, leaving the opposite position. So after the flatten: reconcile from the ledger, and alert if `held` isn't 0 or an unknown close in `U` remains | the ledger decides; alert on any leftover |

## Scope recommendation

**Split, and keep #154 from touching the close path.**

- **#154-core, now:** `managed_exit`, no opening sends while paused (E15), and the entry and
  recovery rows E1–E15 and R1–R10 on the two-variable model (`held` from the ledger, `U`
  persisted). The **close path stays exactly as on `main`**: revert #154's close-path edits
  (the lost-close-reply and lookup-error handling in `_close` / the last resort). That
  removes regression C5 at once, because `main` doesn't have it. Until ADR-0022 lands, the
  live 15:50 close keeps `main`'s known behaviour, which is no worse than today.
- **Close hardening, in the ADR-0022 build:** with `qqq_spread_hold_to_expiry=true` (the
  default) the normal path sends **no** close orders, so C1–C7 only run when the setting is
  `false` and for Pause/Stop's managed exit, which under hold mode sends no close either.
  The Kill switch's close is `flatten_all` (orders.py), not the runner's close, and stays as
  it is. So the close rows go into the ADR-0022 PR, tested under `hold_to_expiry=false`;
  the hold path needs only C8 and I6 (booking Alpaca's fills in the watch-only pass).
- **#154-core's close path is byte-identical to `main`** (the PM's decision). `_send` is
  shared by entries and closes, so its #154 changes (S4: keep the ref through a 429 on a
  same-ref resend, the double-entry guard of I8) apply **only when `opening=True`**; with
  `opening=False` it takes exactly `main`'s branch. CODE REVIEWER's check on the next head:
  (a) `_close`, `_last_resort`, `do_final_close`, the watcher's close re-pricing and the close
  branches of `_work_order` are byte-identical to `origin/main`; (b) every `_send` difference
  is gated on `opening`; (c) `main`'s close tests give identical results against the new
  runner. C2/C4, I4 and the close-side S4 land in the ADR-0022 build.
- **Accepted interim risk (accepted by the PM on 2026-12-16; the user can overrule):** reverting #154's close-path edits
  restores `main`'s behaviour, where a lookup **error** at the close deadline counts as
  missing, so a second close can be sent next to the first (CODE REVIEWER's old H3). That's
  no worse than today, but it is a known double-close risk on live days until ADR-0022
  ships, and afterwards only while `hold_to_expiry=false`.
- **Why this split is safer:** the six rounds all failed on interactions between the entry
  recovery and the close recovery inside one PR. Separating them halves the state space per
  review. Under hold mode the close recovery mostly stops being exercised on live days.

## Test shape

One parametrized case per row, driven through the runner (as `test_qqq_recovery_table.py`
does now), each asserting the after-state **and** the invariants it touches: no cancel
without a replacement or `held=0` (I3), no second close while a close is in `U` (I4), never
`entering` with `held>0` after the window (I5), never `skipped` / `closed` without the
evidence (I6), an error never removing an order from `U` (I1), and no entry order in `U`
at a close or 16:00 without an alert (I7). The surviving mutations should be killed by asserting I1–I10 directly.

## Part-filled entry (more than 1 spread)

As soon as part of an entry fills, the day is `open` with that part, and its working order stays in
`U` (E13, E14, I5): the state recovery already had, now reached by the normal entry too. `entering`
still means that nothing is booked. With 1 spread there is never a part, and nothing changes.

| Event with 3 of 10 held and 7 working | Result |
|---|---|
| 2 more fill | the records grow to 5, those 2 at their own price |
| a re-price | cancel, confirm, send only the rest, then book what filled meanwhile |
| 15:00, Pause | the rest is cancelled, the part is held |
| crash or restart | `U` is cancelled, a late fill is added, the rest is never sent again |
| Emergency stop | every fill of the entry orders is booked first, also one the worker never read; then its closes are booked at their real prices. An order it can't confirm cancelled, or a fill without a price, is reported and alerted. What the first pass can't read is added by the pass a minute later, also to records the kill has closed but not priced yet |
| the ledger is behind, unreadable or slow (3 s), or the save fails | nothing is booked now and the orders go on; tried again after 2, 4, 8, 15 and then every 30 s |
| the two legs differ | not recorded as whole spreads while the rest works; the entry's end books what the entry orders filled, and alerts the difference |
| an order fills once more after its cancel was confirmed | the entry's end reads its orders again and adds the fill; an alert if more is held than wanted |

- **One count.** `entry_late_fills` (each order's cumulative fill) is the only list that counts.
  `entry_order` keeps the entry's own history; a fill in both counts once.
- **One write.** Leg records, booked fills and the day's row are one transaction. A failed one puts
  the worker's copy back to what is stored.
- **On the row:** `entry_target`, `entry_working`; the reason reads "sold 3 of 10 @ 0.33 credit,
  still filling". The API gives `entry_held`, `entry_wanted`, `entry_filling` in today's session.
- **An older version** reads such a day as E14: it cancels the rest and holds the part. Only fix 1's
  version also books it the next morning; `5a5ba6a` and `313fde2` can't, so go back to fix 1 at most.
- **Prices of the legs** can come after the net price. They are taken when they come; until then the short
  leg stands at the net credit and the long leg at 0, so the day's credit is always right.

**Coming back after a stop** (from CODE REVIEWER's review of fix 1):
- Alpaca closed part of an unrecorded day: what filled is opened, then Alpaca's part is booked at its
  own price. Only when its close explains exactly what is missing.
- A close found on a later day is booked on the day it happened.
- An entry order that can't be read after the close is read again: for half an hour the same day, every
  5 minutes for an earlier day. Until then nothing is recorded at a guessed price.
- Back only after the close, the same day or later, with recorded parts: its last orders are settled first, then
  Alpaca's own closes are booked and the day is classified (from 16:04 on the same day).
- **Known limit:** a save that is written and then still reports an error leaves the worker with the older day.
  A fill after that can be booked at the limit price, and the next morning may not book the day. No natural
  cause is known.
