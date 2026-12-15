# ADR-0017: Natural-price entries without a signal floor; stub holds, never skips

Status: **Accepted**, live on b6596d4 since 2026-12-15 16:59 ET (SYSTEM MAINTAINENCE's restart, relayed by the PM). XSP: #136 (checked at fbd0fdd) and the wait-resume #139
(checked at cb05b2d). QQQ: #141 (checked at e9342e3). · Date: 2026-12-15 · Source: the user's decision, relayed by the PM
· Supersedes: ADR-0016's **floor** (the natural credit at the signal, and XSP's
raise-only `entry_min_credit`) and its **stub skip at the signal**. The rest of ADR-0016
is unchanged.

## Context

ADR-0016 (live since 2026-12-10) sends both entries at the fresh natural credit, floored
at the natural credit at the signal. When the natural fell below the signal's value, the
order rested at the floor until filled or 15:00, so a day could end with no position.
The user, relayed by the PM: "i don't want to skip any day", and chose "No floor at all"
for both XSP and QQQ.

## Decision

- **No signal floor.** Every try is priced at the **live natural credit** (QQQ: short
  bid − long ask; XSP: the two short bids − the two long asks, one complete 4-leg order),
  rounded down to the cent, until filled or 15:00 ET. It follows the natural down as well
  as up. XSP's floor at the signal's natural is removed; `entry_min_credit` stays only
  as an optional fixed minimum, **unset by default** (#136).
  - A credit of zero or less is never sent (the executors already refuse it).
  - **QQQ** keeps `qqq_spread_min_credit` (0.02) as the absolute minimum: every try is
    max(fresh natural, 0.02). The 0.02 is a sanity bound, not a signal floor. `entry_floor` is gone from the session data; each try
    records `min_credit` instead of `floor` (QQQ LIVE, branch `feat/qqq-entry-no-floor`).
- **The stub check holds and never skips, at the signal and on every later try** (the
  user, relayed by the PM). The thresholds are ADR-0016's: the natural must be within
  QQQ 0.05 / XSP 0.20 of the mid.
  - **At the signal:** a stubbed book sends no order; the app re-reads every 1 s until
    the book is clean, then enters at the fresh natural. If it never clears, the day ends
    unfilled at 15:00.
  - **On later tries:** no new order is sent at a stubbed price; the app keeps
    re-reading, and a resting order is left as it is. The entry continues once the book
    is back within the threshold. So a bad print mid-entry can't sell for cents.
- **Data problems at the signal hold too** (the user, relayed by the PM): a missing
  quote, a leg spread wider than allowed (XSP `max_leg_spread`) or a stale spot no longer
  skips the day after a grace window. Both strategies re-check every 1 s until the entry
  cutoff and enter once the data is clean; nothing is ever sent on bad data. This
  supersedes XSP's 120 s `entry_grace_seconds` skip and QQQ's missing-quote skip at the
  signal (ADR-0016). If the data never clears, the day ends unfilled at the cutoff.
  - **XSP as built** (the user: "Wait until cutoff"): at the signal, a missing or stale
    quote or spot, a wide leg, a failed chain lookup or an implausible credit is
    re-checked every 1 s until the entry cutoff, replacing the 120 s grace skip. Only an
    unreadable fund snapshot still skips at the grace. Because the wait can run for
    hours, `min_minutes_to_close` is measured at min(now, entry time + grace), not at
    "now", so a long wait isn't mistaken for an early close. A worker first started late
    is still measured at its real start, and one started after the grace is recorded as
    missed, as before.
  - **QQQ, two more holds** (the user, relayed by the PM):
    - missing or invalid first-hour bars at 10:30 **wait**, re-checked until 15:00, then
      the normal signal and entry run; no skip. The late-start rule (a runner first
      started after 10:40 marks the day missed) stays, and applies to a late runner start,
      not to late bars;
    - a clean mid credit under `min_credit` (0.02) at the signal **waits** until it is
      ≥ 0.02, up to the entry deadline (15:00, or 12:50 on a half day); the stand-down
      is removed (ADR-0016 had kept it).
    - As built in #141 (checked at e9342e3): the stub, bad-quote
      and low-credit waits are **one gate**. The first order is priced only off a read
      that is fresh and valid (no missing, one-sided or crossed leg), with a mid credit
      > 0 and ≥ 0.02, a natural, and no stub; quotes are re-read every 1 s with no
      order. The entry guards are re-checked before that first order. The session
      records `entry_quote_wait` = {seconds, reasons, last, cleared}.
    - Bad first-hour bars (incomplete, a missing first or last minute, invalid) are
      re-fetched every 5 s until 09:30–10:29 is usable (`entry_bars_wait`).
    - **Deadline edge guard:** no first order within `reprice_seconds` (15 s) of the
      entry deadline (15:00, or a half day's close).
    - **A crash or service restart resumes the wait:** `entry_waiting` is saved when a
      wait starts, and a restart picks it up; the late-start rule doesn't apply to a
      resumed wait, and a resumed wait retries the fund read for its own grace. The
      late-start check is otherwise done once, on the runner's own start.
    - **A deliberate pause, stop or kill switch ends the wait:** the day is skipped with
      no order, and a later Start the same day can't resume it and enter late. The
      mechanism is an **optional** per-strategy hook, `end_entry_wait(reason)`, called
      on every pause path in `strategy_controls` (UI or `POST /{key}/stop`) and by the
      kill switch (`dashboard._end_entry_waits`, when `kill_all` returns, after the
      workers are cancelled and the flatten has run, and before the ledger reads). A strategy without the hook is skipped. If the hook
      fails, the pause or kill still succeeds, and the failure is logged and journaled at
      error level ("check the session before starting again"). XSP's wait-resume (#139)
      adds its own `end_entry_wait` on this shared hook, so a pause, stop or kill ends
      XSP's 09:45 wait the same way.
  - **No price-, quote- or data-based skip remains.** Once a day has a signal and a
    size, the only way it goes unentered is no fill by the entry cutoff. The skips that come before pricing
    are kept (the user, relayed by the PM): QQQ's flat first hour, its late runner start
    after 10:40, and a fund snapshot or sizing that is unavailable or gives zero units. XSP's half-day skip is
    removed by [ADR-0018](0018-xsp-trades-half-days.md) (#137, merged; live after the
    next restart).
  - **QQQ:** a stubbed read (natural < mid − 0.05) keeps the resting order and re-reads;
    it never sells at the stub and never skips. Holds are logged, one warning per
    stubbed stretch (at d4628a5 the signal-time waits are recorded in `entry_quote_wait`).
  - **XSP (#136):** the same: a natural more than `entry_max_natural_gap` (0.20) below
    the mid is "held for a stub" (logged once per stretch); the resting combo keeps
    resting and is re-read each second, never cancelled for a stub, and with none resting
    no order is sent. Pricing resumes at the natural once it clears.
  - **QQQ at 10:30** (branch `feat/qqq-entry-no-floor`; the user: "Keep waiting, never
    skip"): no order until a clean read, then the first order at that read's natural.
    `stub_wait_seconds` (10) is now only the delay before one warning. If the book never
    clears, the day ends unfilled at the 15:00 deadline ("entry_unfilled (the book stayed
    stubbed …)", one alert, no order sent). `no_trade:stub_quote_at_signal` is removed;
    the wait is recorded in `entry_quote_wait` (above).
- **Unchanged from ADR-0016:** the 1 s re-read; resend only on a 1¢ move (QQQ at most every
  3 s); the same quantity sized at the signal, no re-cut; no PATCH (ADR-0015 parked);
  closes, stops, emergency exits and XSP's legged completion path; the size logging and
  the paper caveat.

## Consequences

- **Fills can carry more maximum loss than the sizing assumed** (accepted by the user).
  Without a floor, a natural that shrinks after the signal is filled at the lower credit.
  XSP's max loss per fly is (wing − credit) × 100 and QQQ's per spread is (width − credit)
  × 100, so each cent of credit lost after the signal is a cent more of risk per unit, on
  the quantity sized at the signal. ADR-0016 had removed this risk; ADR-0010 had accepted
  it.
- **No skipped days for price, quotes or data.** An entry no longer rests at a floor the
  market has left, and a stubbed book or bad data only delays it. A signalled, sized day
  goes unentered only if nothing fills by the entry cutoff (for example, a book that
  stays stubbed all day).
- **A restart during a signal-time wait:** QQQ resumes the wait (no order had been
  sent). Once an order has been sent, a mid-entry restart still cancels and never
  re-enters. For XSP the signal-time wait runs before the session's entry row: a worker
  that first starts more than `entry_grace_seconds` (120 s) after 09:45 records the day as
  missed. The user then chose "yes, resume the wait like QQQ" (#139, stacked on #138):
  - when the 09:45 wait starts, the day is saved as `waiting`, with
    `reconciliation.entry_waiting` {since, kind, why}, before any order;
  - a fresh runner finding it resumes the wait instead of applying the late-start rule,
    re-planning live strikes and size every second, and enters once clean, up to the
    cutoff; a resume at or after the cutoff ends unfilled with an alert;
  - `waiting` becomes `entering` (legs, body, qty) and is saved before the first POST, so
    a crash after that POST is cancelled by its `tsys-` id on the next restart;
  - a halt during a wait skips the day; a pause, stop or kill closes the row as skipped,
    with no order; an earlier day's `waiting` row is closed by `recover_stale`;
  - `has_unfinished` excludes `waiting` (nothing was sent), so a wait never holds an exit
    or flatten open.
  - A transient error inside the wait (a DB, chain, fund or subscribe read) is logged and
    retried the next second, never ending the wait (#136).
  - The fund snapshot, read once the quotes are clean, gets its own grace from its first
    failed read; an unreadable snapshot still skips after that grace (a kept skip). Restarts are outside market hours by rule,
  so this should rarely matter.
- **A QQQ "first-hour" entry can come hours late.** If the 10:30 bars arrive late, the
  signal is still read from the first hour's bars, and the entry goes out when they
  arrive, at that moment's natural, with the 10:30 sizing.
- **A late signal-time entry is possible.** If the book or data at the signal stays bad
  for a long time, the entry starts later, at that moment's natural.
  - **XSP (the user: "Live strikes + live size"):** during the 09:45 wait, before any
    order, the strikes **and** the quantity are re-picked from live data every second.
    Once the first order is sent, the quantity is fixed for the rest of the entry
    (re-centering under ADR-0019 keeps it).
  - **QQQ:** keeps the strikes and quantity from the 10:30 signal.
- **XSP's natural is not always marketable on Alpaca paper** (correcting ADR-0016's
  "fills become immediate"). On 2026-12-15 the XSP combo at the natural rested from
  09:45:00 to 09:56:45 (479 refreshes, many resends between 4.28 and 4.45) before it
  filled (XSP session). Multi-leg combos on paper don't always fill at a limit equal to
  the summed leg quotes, so XSP entries can rest and resend for minutes, and the spot can
  drift away from the body meanwhile. Why paper does this is not yet known.
- **Directional drift is filled, not avoided** (for XSP with nothing filled, see
  [ADR-0019](0019-xsp-recenter-unfilled-entry.md): it re-centers). Strikes stay fixed at the signal, so a late
  fill after a big move enters a fly or spread far from where it was planned, at that
  moment's natural.
- **The per-try stub hold is the remaining guard against a bad book.** QQQ has no per-leg
  width check (ADR-0016), so for QQQ this hold is the only check after the signal.

## Where in the code

- **XSP (#136):** `backend/app/strategies/iron_fly/runner.py` (`_enter_combo`: the
  natural with no floor and the per-try stub hold; `_enter` and `_plan`: the signal-time
  data and stub waits, `min_minutes_to_close` measured at min(now, entry + grace)),
  `params.py` (`entry_min_credit` optional and unset); tests in
  `test_fly_natural_entry.py` and `test_iron_fly_sim.py`.
- **QQQ (branch `feat/qqq-entry-no-floor`, PR to come):**
  `backend/app/strategies/qqq_credit_spread/runner.py` (the quote gate, bars wait,
  deadline edge guard, resumable `entry_waiting`), a comment in `params.py`; tests in
  `test_qqq_natural_entry.py`.
