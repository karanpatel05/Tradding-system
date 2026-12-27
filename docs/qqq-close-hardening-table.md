# QQQ close hardening (ADR-0022 PR B): the state table

The table comes before the code, and each row gets one test labelled with its id. The scope is the
runner's close path when `qqq_spread_hold_to_expiry` is **off**. The rows come from ARCHITECT's
state machine (C1–C15, K1, I1–I10). Each row was surveyed against `main` 00745dd with a probe and
then independently verified (2026-12-22).

With the setting **on** (production), the normal path sends no close order. Most of this table
therefore runs live only when the setting is turned off. The kill-switch rows are the exception:
they run on any day. A guard test (G1) pins that, with hold on, no close order is ever sent and
the H-row outcomes are unchanged.

## Survey result on main (hold off)

| Row | On main | What the probe showed |
|---|---|---|
| C1 | holds | A lost reply whose order filled is found by the by-ref lookup at 15:54:45 and booked at its own fill. |
| C2 | holds | A lost reply whose order rests is found by the lookup and cancel-confirmed by the last resort before its replacement. |
| C3 | partial | The close is resent correctly, but the lost reply is counted as a REJECTION (`_close_rejects` += 1, 15 s back-off) and alerted as "close REJECTED by Alpaca". |
| C4 | **fails** | The lookup errors and the order is unlisted. The ref is dropped, and the last resort sends a NEW close at 15:55 while the first still rests: **two live closes** (I4). |
| C5 | partial | The lookup errors and the order is listed. `_close`'s blanket cancel of listed orders manages it, but the ref is never resolved, and the false REJECTED alert and the reject count still happen. |
| I1 | **fails** | A close ref whose lookup errors is kept nowhere (`data.unsettled` = [], the ref survives only in the free-text `detail`) and is never looked up again. |
| I4-429 | **fails** | A 429 on a same-ref close resend drops the ref (`opening=False`), so a fresh close goes out while the first rests. |
| C6a | **fails** | Restart after a close filled mid-POST: the day is booked "already flat at Alpaca" with **no P&L**. |
| C6b | **fails** | A lost close that filled is booked at `last_limit` 0.25, not its fill 0.20: **a wrong P&L**. |
| C7 | **fails** | Reprice cancel-confirms, then the replacement is refused (422, or a 429 burst at 15:55, or a ledger-read timeout). The day is left with **no resting close** for 2–48 s. Eight 429s at 15:55 reach `CLOSE_MAX_REJECTS`, and then there is no close for the rest of the day. |
| C8 | holds | An open or closing day at 16:04 goes to the 16:04 path. |
| C8c | **fails** | A `closed` day whose ledger still holds a spread after 16:00 (a lost entry order filled after the close) is never revisited, and nothing alerts. |
| C10 | **fails** | The watcher's ledger-drop branch books a lost close at `last_limit`, not its fill, and the ref is never cleared. |
| C13 | **fails** | A lost close resolved later never has its order id recorded in `closes[*].order_ids`. |
| C15 | **fails** | The ledger holds more than `open_qty` at the close (an unfolded late entry fill). The close sends 2 and books 1: the second spread's credit and debit are never booked. A race variant fails the same way. |
| I7a | **fails** | An entry order whose cancel is unconfirmed at 15:50 blocks the close (`close_blocked`). This is #154's named exception. Required: close for `held`. |
| I7b | unclear | Blocked by I7a: re-check the entry at each close step after the close is sent. |
| I7c | **fails** | A late fill that grows `held` after the close was sent or filled only alerts. It never gets a follow-up close. |
| K1-runner | **fails** | A close with a lost reply never enters U, so a kill (or anything else) can't see it. |
| K1-kill | **fails** | After `flatten_all`, nothing reads the QQQ session: no alert for an unknown close still in U, or for a ledger still holding. The only signal is `fully_flat: false` in the HTTP reply. |
| M10a | **fails** | Hard restart while the 15:50 close rests: the new worker cancel-confirms it and sends a second close (no double, but not "no second close"). |
| M10b | **fails** | The same, with a lagging open-orders listing: **two live closes**. |
| H19 | holds | An after-close check failing past midnight is retried the next morning (hold off), for the same worker and for a fresh one. |
| H20 | partial | D03/D04/D06 tests exist on main and pass, but no test pins D03 on its own (removing the save survives). |

## One root cause behind most failures

Close orders never enter U. In `_send`, the save-before-POST (`new_ref` + `track`) and the 429
ref-keeping are gated on `opening`. On a lookup error the ref is dropped, and `_work_order` returns
a lost reply as `rejected`. That explains C3, C4, C5, I1, I4-429, C6, C10, C13, M10 and K1-runner.

## Proposed split (the PM's call)

**B1: close refs in U.** One root cause, reviewable on its own. In this order:

1. Save the close ref in `data.unsettled` (side `close`) before the POST, and its order id as soon
   as it is known. A close leaves U only on a confirmed terminal status or a 404 (I1).
2. Resolve close refs from the open-orders listing by `client_order_id` (state resting, id known).
   This must land **before** step 3, or C5 regresses (CODE REVIEWER's #1 on #154).
3. The gate: no new close while a close ref in U has an unknown state. Alert once per ref, and
   retry the lookup with back-off (I4, I10).
4. A lost reply is not a rejection: it never counts toward `CLOSE_MAX_REJECTS` and never sends the
   REJECTED alert. Real 422s still count. A 429 on a same-ref resend keeps the ref.
5. On restart, a close in U found resting is adopted and chased (C2), never cancel-and-resent at
   the same limit (M10). An unknown one: send nothing.
6. Ledger 0 with no close fill booked: resolve each close in U by ref, or from activities, and book
   at its own fills. Never "already flat" with no P&L, and never a `last_limit` price (C6, C10,
   C13).

Rows: C1, C2, C3, C4, C5, I1, I4-429, C6a, C6b, C10, C13, M10a, M10b, K1-runner, H19 (hold off),
H20-D03, G1.

**B2: the close's interactions with the entry, and the reprice.** C7, C15, I7a/b/c, C8c, K1-kill.
Four of these are design decisions (below).

## Design questions before B2

1. **C7 (ARCHITECT).** Two options:
   - **(a) No new broker API.** Run every pre-send check (cap, back-off, reads) before the cancel;
     if the replacement is refused, resend at once at the old limit in the same step; 429s don't
     count toward the cap; and give the last resort's send a deadline that rides out a 429 burst.
     A gap remains: about 1 s between the confirmed cancel and the resend.
   - **(b) PATCH /v2/orders/{id}.** Tested on Alpaca paper for mleg on 12-09 (shared
     `mleg-replace-result-2026-12-09.json`): 200 in about 250 ms, legs and client id kept, old
     order `replaced`, never a moment with no order. A same-limit PATCH returns 422 ("not
     changed"). This is the cleaner close.
2. **C8c (ARCHITECT).** A `closed` day that still holds a spread after 16:00: reopen it (status
   back to `open`, `open_qty` = held, folded at the late fill's own prices, then the 16:04 path),
   or mark it `error` with an alert and leave the booking to a human? Reopening changes a terminal
   status, and `store.save` must allow it.
3. **I7a (ARCHITECT).** Remove #154's `close_blocked` exception. `_close` cancels only listed
   **close** orders (entry ids are left to the entry side), and the close is sized from `held`.
   The step loop re-checks the entry before every close step, and a late fill after a close gets a
   follow-up close plus an alert (I7b, I7c, C15). How should the exception come out?
4. **K1-kill (BACKEND).** After `flatten_all`, read today's QQQ session: resolve each close in U by
   ref and listing, re-read the ledger, and alert if `held != 0` or an unknown close remains.
   Where does it go: `dashboard.kill_switch`, `orders.flatten_all` or `kill_share_close`? Who
   builds it?

## B1 as built

- **Close-side U is `data.close_unsettled`, not `data.unsettled`.** The entry machinery treats
  every member of `data.unsettled` as an entry order: `_settle_unsettled` cancel-confirms them,
  `_entry_ids` marks them opening, and `_entry_pending` keeps the entry side busy. Close refs go
  in a separate list under the same rules: saved before the POST, the id added once known, out
  only on a confirmed terminal status or a 404 (I1).
- **`_resolve_close_unsettled`** runs first in `_close`, in `_last_resort`, in the watcher's
  ledger-drop branch and after the close. It resolves refs from the listing by
  `client_order_id` (C5), then by lookup. It books a close found filled at its own fill
  (`_found_close`, its id recorded: C1, C6, C10, C13), never twice. It returns `unknown`
  while any member is unknown, and then nothing new is sent (I4). An unknown member is looked
  up again at most every `CLOSE_U_RETRY` (15 s) and alerted once per ref (I10).
- **New close outcomes, never counted toward `CLOSE_MAX_REJECTS`:** `unknown_state` (the reply
  was lost and the lookup failed) and `not_landed` (the lookup confirmed nothing landed; the
  watcher re-sends). A 429 on a same-ref close resend keeps the ref.
- **Restart (M10).** A close resting in `close_unsettled` that this worker didn't send is
  adopted: it is recorded as the working close and not re-sent. The watcher counts it as
  working when the listing lags, and `_close` cancel-confirms it before any new close. The
  adopted order rests at its limit until the 15:55 last resort re-prices it (the mid-rule
  re-pricing between 15:50 and 15:55 isn't resumed after a restart).
- **No evidence, no price.** A lost close still unknown when the ledger drops stays `closing`,
  alerted once, and is never booked at `last_limit`. One that turned out not to have landed
  while the ledger dropped goes to `_close_unpriced` (an alert; booked by hand).
- **K1 (moved into B1 by the PM: it runs every day, hold on or off).** The QQQ side is
  `QqqCreditSpreadStrategy.after_kill_reconcile() -> list[str]` (it calls
  `runner.after_kill_reconcile(day)`). BACKEND's kill path calls it after `flatten_all`
  (ADR-0017's kill hook) with a timeout and a second pass about 60 s later. It acts only on the
  day's own close orders in `close_unsettled`: one still working is cancel-confirmed, one that
  filled is booked at its own fill. Before the bell it re-reads the ledger, and anything still
  held is a problem; after the bell a held spread is the hold-to-expiry case. It returns the
  problems it can't resolve, and sends no new orders.
- **U = `unsettled` ∪ `close_unsettled` (ARCHITECT).** The paths that decide whether a day is
  clean read both lists:
  - startup recovery (`_resolve_stale`) books a close in `close_unsettled` that filled, and
    never marks the day "flat on a later start" while one is unknown;
  - the K1 hook;
  - the Pause/Stop worker's keep-running check (`_u_pending`).

  Tests cover a day whose only open item is a close in `close_unsettled`.
- **Adversarial review (3 reviewers, each verified):** two real bugs, both fixed.
  1. A partial fill from a re-priced close was never booked when the replacement then ended
     `unknown_state` or `not_landed`, and the rest was never re-closed (a regression from
     main). Now the work's fills are booked before those returns. The resolver knows what was
     booked from an explicit `data.close_booked` list of order ids, written by `_settle_close`,
     not from a work record's fill price.
  2. The watcher trusted a stale "resting" entry when the listing was empty, so a close
     cancelled outside the runner blocked a re-send. It now reads the list again.

  The reviewers' probes are now regression tests (`_review_*.py`). One probe expected
  "closed" while the replacement's state stayed unknown. That is I4 working: no second close
  while one may be live.
- **CODE REVIEWER on #188.** The entry path was proven unchanged (a differential of 62
  traces; 32 whole days; with hold on, byte-identical and no close sent). One should-fix: the
  resolver dropped a filled close and recorded it before `_settle_close` had booked it, so a
  ledger read error after the close, or a lagging ledger, lost the fill. Now the member stays
  in `close_unsettled` until `close_booked` records the booking. A lagging ledger keeps it as
  `filled_unbooked`, which blocks a new close (one would over-close), and after-close retries
  instead of giving a verdict. Their surviving mutants (M07, M11, M13, M33, M46, M60) are
  pinned by `_review_cr188_*.py`.
- **CODE REVIEWER on #189.**
  - The close's booking is one transaction: `store.close_legs_and_save` writes the leg rows
    and the session (P&L, open_qty, `close_booked`) together. A cancel or crash between the
    two writes, for example a kill hook's timeout, can no longer leave the legs booked and the
    session not, after which the next pass booked $0.
  - Two concurrent reconciles of a day (two kill presses, or one beside the kill's 16:04
    one-shot) are serialised by a per-day lock, with the session re-read inside it, so no
    update is lost.
- **CODE REVIEWER on #188, round 2.**
  - The day's lock is re-entrant and taken on every path that books a close: the resolver
    and `_settle_close` (the worker's `_close`, watcher, last resort and stale path), the
    kill reconcile, and the after-close resolve. The resolver takes the stored booking
    fields into the caller's copy when it takes the lock, keeping that copy's other unsaved
    changes.
  - `close_legs_and_save` also refuses, inside its transaction, an order id already in the
    stored `close_booked` (then the caller takes the stored booking), so a worker restarted
    beside the kill's second pass books once.
  - When the ledger is flat, the day's "closed" status, reason and exit price are written in
    the booking's own transaction.
  - After the close, a booking that fails, or waits for a lagging ledger, is retried, never
    given the "still open" verdict. It logs once a minute and alerts once after
    `WATCH_ALERT_AFTER`.
  - The day locks are per event loop, as `_classify_lock` is.
- **CODE REVIEWER on #188, round 3.**
  - Round 2's booked-id refusal worked per order id, so a close booked in part (1 of 2)
    could never book its later fill. The rest was then closed unpriced, "already flat",
    with no alert.
  - Now `close_booked` maps each order id to the quantity booked, from the per-order
    `filled_by` that `_work_order`, `_found_close`, the watcher and the last resort record.
    The resolver re-books a close whose fill has grown.
  - The store's guard is optimistic on `open_qty`: it refuses only when the stored
    `open_qty` is no longer the copy's `before`, so another path already booked that drop.
  - The watcher returns for a day that is no longer holding.
  - The after-close alert's once-only flag is in memory, so it alerts again after a
    restart (accepted).
- **CODE REVIEWER on #188, round 4** (multi-contract partial closes; live is capped at 1).
  - The working order's fills are recorded when `_work_order` returns it working at the
    15:55 deadline. That deadline's settle books the partial at its own fill, not the last
    limit, and records its quantity, so the partial is never left "filled_unbooked", which
    had blocked every later close and let the spread ride to expiry.
  - `close_booked_px` keeps each booked order's average prices next to its quantity. A
    later fill of the same order is priced as the delta
    (n × avg_now − b × avg_booked) ÷ (n − b), per leg and net, because Alpaca's averages
    are cumulative. This holds whether the watcher, the resolver after a restart or the
    last resort books it.
- **Tests:** `tests/test_qqq_close_hardening_*.py`, 126 of them, including the reviewer's
  round-2 probes (P1–P5, P2b) and direct tests of each layer: the locks never overlap, a
  stale copy never re-books, a refused booking hands back the stored P&L. Each round-2
  change was mutation-checked and every mutant is caught. Equivalent mutants: dropping the
  in-memory record clean-up when a booking raises (no caller saves after it). The
  after-close lock was removed as redundant, since the resolver takes it.

## Known gaps (multi-contract partial closes; merged as is: the user, 12-23, "merge now, fix later")

**When they apply:** only when the app sends a QQQ close, that is, with
`qqq_spread_hold_to_expiry` **off**. Hold is on by default, and on normal days QQQ sends no
close. (b) and (c) need qty ≥ 2–3. They come from rebuilding per-fill prices from Alpaca's
cumulative order averages and `open_qty`.

- **(a)** A close fill that lands between `_work_order`'s last poll and the 15:55 settle's
  ledger read is booked at `last_limit`, not at its fill. With qty ≥ 2 the order can then be
  left `filled_unbooked`, and I4 blocks further closes, so the remainder is held into
  expiry; the after-close alert fires. With qty 1 the day closes, but at the limit price,
  not the fill. (Probe q3.)
- **(b)** A split fill across a re-priced pair (A part-filled and cancelled, W part-booked
  then filled more) is priced at W's cumulative average, so the day's P&L can be off.
  (Probe q1: −$15 shown, −$25 true.)
- **(c)** A ledger that lags `filled_qty` can leave the last contract of a ≥3-lot close at
  the cumulative average. (Probe q2: −$65 shown, −$75 true.)

**Rule:** The follow-up redesign (multi-lot closes booked from Alpaca's per-fill FILL activities) is required before the 15:50 close is turned back on (hold_to_expiry OFF) with qty > 1.

**Guard (2026-12-27):** with hold off, a day sized from the fund trades 1 spread, with an alert.

**Pinned:** `backend/tests/test_qqq_close_hardening_known_gap.py` has q1, q2 and q3 (with and
without a restart), plus q3's 1-contract variant (the day closes, but at the limit price),
all as `xfail(strict=True)`. The fix turns them green and must then remove the markers.

# B2a: the send side (C7, I7a, I7b, C15 for the first close)

ARCHITECT's decisions of 2026-12-22, and the PM's split (B2a now; the FILL-activities
redesign; then B2b: I7c, C8c and C15's after-a-close case).

| Row | Before | Event | Required | After |
|---|---|---|---|---|
| C7a | a close resting; a re-price is due | the replacement is refused (a 422 that isn't an intent mismatch, or a 429) | resend at the cancelled order's limit in the same step (bounded); never "nothing resting" beyond the ~1 s cancel→send gap (accepted) | `closing` with one resting close |
| C7b | the 15:55 last resort | the cap or back-off is due, or a ledger/account read fails | checked **before** any cancel; a read failure raises with the resting close untouched | the resting close kept |
| C7c | a close send | a 429 (refused, nothing landed) | never counted toward `CLOSE_MAX_REJECTS`; the last resort's send window rides out a burst | not capped |
| C7d | the cap is reached anyway | – | alert loudly "close abandoned: holding to expiry"; the day joins the 16:04 hold classification, never silent | `expiry_pending` (or a pin) by the 16:04 path |
| I7b | the same | each close step | the entry re-check runs before the close path on every pass from `final_close` (already true; pinned) | – |
| C15 | `open_qty` 1, the ledger 2 (an entry fill not folded yet) | the first close is due | send nothing this pass; the next re-check folds the fill (the entry's own booking, into the still-open legs); then the close sends and books the folded quantity | `closing` for 2 |

**I7a moved to B2b.** With I7a alone, the close goes out beside a still-working entry order.
A late fill of that order then arrives after the close: I7c's follow-up close and C8c's reopen,
both in B2b. In B2a it would only be alerted. #154's exception (the close blocked until the
entry side settles the order, its fill then folded and booked) books that case correctly, so
it stays until B2b replaces it with I7a, I7c and C8c together (`test_rev6`, `test_rev9_n08`
and `test_e16` pin it). B2a therefore changes nothing in the entry/close interplay.

**Review round 1 (adversarial, before CODE REVIEWER).** Three reviewers found the same two
holes, and both are fixed:

- **C7b.** The last resort's confirmed-unfilled cancel now drops that order from
  `close_unsettled` at once, as the re-price path does. Its listing read is taken before
  the cancel and reused. No read now stands between that cancel and the takeable send.
  Before the fix, one failed `get_order` or listing read left nothing resting for 15 s or
  5 s at 15:55.
- **C7a "bounded".** A refusal that the old-limit resend absorbed is no longer silent.
  - A 422 counts toward `CLOSE_MAX_REJECTS` with its back-off, as B1 did, and at the cap
    the day takes C7d's abandon path.
  - No resting close is cancelled to re-price while the day is capped, backing off, or
    paused after a 429.
  - A 429 the resend absorbed is never counted (C7c). It pauses re-pricing for
    `CLOSE_REJECT_BACKOFF[0]`.

  Before the fix, a price Alpaca kept refusing caused about 135 silent cancel, refuse and
  resend cycles from 15:55 to the bell, and about 90 from 15:50 to 15:55. Nothing was
  counted or alerted. Pinned in `test_qqq_close_hardening_b2a_review.py`.
- **C7d while a close still works.** An absorbed 422 can now reach the cap while the
  old-limit close still rests. In that case the ABANDONED alert names that order and its
  limit, says it stays working until the bell, and says to cancel it before closing by
  hand. It never says "close by hand" on its own, because a hand close beside it could
  close twice. If that order then fills, the day is booked `closed` at the order's own
  prices and is never classified as held.
- **Random interleaving probe (160 runs: 80 seeds × qty 1/2).** 159 of 160 passed on
  the fix. The one exception, seed 47 qty 2, is known gap (a). The extra listing read
  before the cancel shifts the seeded draws, so that seed now runs a different scenario:
  1. A lost reply.
  2. The order lands and is adopted.
  3. It fills 1 of 2.
  4. Every ledger read times out from then on.

  That leaves the order `filled_unbooked`. `close_unsettled` stays unknown, so nothing
  more is sent (I4), and the rest is held into the bell. The cause is the qty ≥ 2 booking
  that the FILL-activities redesign fixes. It is not a B2a send-path issue.

**CODE REVIEWER round 1 (#195 @9789c45).**

- **entry-1, blocking, fixed.** C15's wait is now bounded.
  - It waits only while entry work is left that could fold the excess (`_entry_pending`), and never past 15:55.
  - Otherwise the close goes out for what the account and ledger hold, with one alert saying the excess contracts need booking by hand.
  - Before the fix, an entry whose lost reply was looked up as "missing" but had landed partly filled left U empty. The day then logged about 39 quiet waits, sent no close and was still open at the bell.
- **send-1, fixed.** A day already abandoned at the cap (`close_abandoned`) seeds the cap at startup. A restarted worker never re-prices it, never cancels the named kept close, and never sends a second ABANDONED alert.
- **send-2, open.** A 403 (buying power, PDT) is not resent at the old limit. This is the same on main and follows the spec; it is ARCHITECT's call.
- **send-4.** M07 (a 15:50 re-price 429 outlasting the resend window) and M29 (the reused listing holding the cancelled order) are now pinned.

Pinned in `test_qqq_close_hardening_b2a_review2.py`.
