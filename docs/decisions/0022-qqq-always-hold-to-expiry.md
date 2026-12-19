# ADR-0022: QQQ always holds the spread to expiry (no 15:50 close)

Status: **Approved, not built.** The user chose the rule and answered its questions (via the
PM). QQQ LIVE builds it after #154 merges (same runner file); BACKEND builds the backtest part. · Date: 2026-12-16 · Source: the user's decision, relayed by the PM: "Always
hold to expiry", chosen over "close only on pin risk" after the PM's pin-risk warning ·
Supersedes: the QQQ close of ADR-0010's final rule (the 15:50 mid close and the 15:55 last
resort). Entries (ADR-0016, ADR-0017, ADR-0021) are unchanged.

## Context

Today an open QQQ spread is closed from 15:50 at the fresh mid, capped at the $1.00 width,
with a takeable-debit last resort from 15:55 (12:50 / 12:55 on half days). A spread still
open after the close goes through the 16:04 after-close step: held to expiry with a
provisional max loss when both legs are in the money (#131, #152), otherwise an error and an
alert. The next morning the expiry reconciler books Alpaca's evidence (#56, #129, #133).

The user has chosen to stop closing and let every spread expire.

## Decision

### 1. No close orders on the normal path

- The 15:50 mid close and the 15:55 last resort are not run. No close order is sent on a
  normal day; the spread is held through the 16:00 expiry.
- Emergency exits are unchanged and stay marketable: the kill switch (`flatten_all`) and
  any flatten still close the spread at once.
- Alpaca's own near-close liquidation is accepted (section 3).
- **A watch-only pass from about 15:44 to 16:04** (QQQ LIVE's design, the same cadence as
  today's post-15:55 watcher) replaces the close. It books Alpaca's fills at Alpaca's
  prices (`_book_broker_liquidation`), keeps the pin-risk alerts (`_check_pin_risk`) and
  sends no close order. Without it, a 15:45 liquidation would no longer be booked the same
  day: today that booking only runs inside the 15:50 close, the post-15:55 watcher and
  `_resolve_stale`, and #152's 16:04 check would raise a false "still open after the close"
  alert for a spread Alpaca had already flattened.

### 2. Every held day ends through the after-close step (16:04 ET, 13:04 on a half day)

The runner classifies the day from the real state, as #152 does: the app ledger and the
Alpaca account must both hold the session's full open quantity on each leg; otherwise the
existing "still open after the close" / broker-close paths run.

- **Moneyness from the regular-session close (a build requirement),** not the after-hours spot the runner reads at
  16:04 today (`_both_itm` uses `feed.spot()`). It uses the close of the 15:59 one-minute
  candle (`minute_bars`, the same source as the 10:30 signal), which is final by 16:04 and
  is the last regular-session trade. It can differ by a cent or two from the official
  closing cross, so spot is only a logged fallback when that candle is missing.
- **A pin band:** if either strike is within a settable band of that close (default in the
  $0.10–0.25 range; the build sets it), the day is classified as a pin, with no
  provisional figure. A cent against the official close, and after-hours moves until OCC's
  17:30 cut-off, decide assignment near a strike anyway; the morning reconciler corrects
  any wrong guess.
- **One status for all three cases:** `expiry_pending`, with `data.held_to_expiry.kind`
  ∈ {`otm`, `itm`, `pin`}. The reconciler's eligibility and #133's awaiting-booking already
  cover `expiry_pending`, so no new reason strings are needed for booking.

| At 16:00 | Expected at the broker | Status at 16:04 | Provisional P&L | Next morning (expiry reconciler) |
| --- | --- | --- | --- | --- |
| **Both legs OTM** | both expire worthless (OPEXP) | `expiry_pending`, kind `otm` | **+credit × open qty × 100, less the fees the reconciler books for a worthless expiry**, plus any partial closes | `settled`, provisional `confirmed` with adjustment 0 when it pairs (or `adjusted`) |
| **Both legs ITM** | short assigned, long exercised: shares net to zero; the loss is the full width | `expiry_pending`, kind `itm` (#152) | the max loss: (credit − width) × open qty × 100, less estimated settlement fees, plus partial closes (#131) | `settled`, provisional `confirmed` or `adjusted` |
| **Between the strikes, or within the pin band (pin)** | the short is assigned, the long expires: **~100 × qty shares** short (calls) or long (puts) overnight | `expiry_pending`, kind `pin`, **no provisional figure**, and a clear alert at 16:04 | none | `shares_open`, realized `None`, an alert to close the shares by hand (they are never sold automatically) |

- **#133 (awaiting booking)** keeps all three cases quiet between Alpaca flattening the
  options and posting the activities (until 09:30 ET the next session day): no false
  `reconciliation_failed`, no drift warning, nothing sent by the kill switch.
- **The provisional booking** generalizes `store.provisional_max_loss` to one function for
  the ITM (short exit = width, long 0) and OTM (both exits 0) cases; the reconciler's
  provisional-base logic (#131) works unchanged for OTM.
- **Views:** the provisional figure shows in session P&L, Live P&L "Today", the Strategies
  Today and net totals, the calendar and the journal (#131), marked provisional until the
  morning booking replaces it.

### 3. Alpaca's 15:45 auto-liquidation

Alpaca closes near-the-money expiring options from about 15:45 ET at market when the account
can't carry the assignment. On this paper account (about $110k) a QQQ spread of ~65 lots
would mean ~6,500 shares (~$4M notional) on assignment, so **most pin days, and many
both-ITM days, will be liquidated by Alpaca before 16:00**. Those days are booked as today
(the runner's `_book_broker_liquidation` from #51, the ledger's broker-close counting from
#52, and #56 for a short-only close): the runner books Alpaca's fills as a broker close at
Alpaca's prices; a one-leg
close (Alpaca closes only the short) books the closed leg at its fill and leaves the long to
expire through the normal evidence. At 16:04 the ledger no longer holds the full spread, so
the day is not classified as held: a fully liquidated day ends `closed` (broker
liquidation) the same day, through the watch-only pass (section 1); a one-leg close books
that leg and lets the other expire. The user accepts this; TRADING MONITOR keeps logging each
day in the shared `qqq-liquidation-vs-mid.md`.

### 4. Pause, Stop and the kill switch with an open spread

Built on #154 (QQQ becomes `managed_exit`, like XSP):

- **Pause or Stop** with a spread open: the strategy goes to `exiting` and the worker keeps
  running in manage-only mode (#154's `run_forever`) through the watch-only pass and **the
  16:04 classification**, sending no close order. Once the day is `expiry_pending`,
  `has_unfinished` is false, the loop returns and the strategy is `stopped`. With nothing
  in flight it stops at once; a resting entry order is still cancelled as #154 defines.
- **Kill switch:** unchanged. It cancels the worker and the app's orders and flattens the
  spread at once (marketable). A kill after 16:00 sends nothing for legs awaiting expiry
  booking (#133).
- **Restart** with a spread open: the runner resumes holding and does the 16:04 step; after
  16:04 the existing stale-session and reconciler paths apply.

### 5. Wording

- Strategy card, panel and the schedule (`strategy.schedule()`'s "Flat exit" item): "Holds
  to expiry" in place of the 15:50 close; after 16:04 one of "Expired worthless
  (provisional)", "Max loss at expiry (provisional)" or "Pin: shares expected tomorrow"
  (with the alert). The 15:55 held-to-expiry notice from #129 becomes the normal state.
- **New fields for the views:** `held_kind` (`otm` / `itm` / `pin`); `held_expected_pnl`
  becomes +credit for OTM and `None` for a pin (today it is max-loss shaped), alongside
  `held_settles`.
- Overview and Strategies totals: the provisional marker as today (#131).
- README: the QQQ "15:50 close" bullet becomes "Held to expiry", with this section's table;
  the architecture overview §4.2 the same.

### 6. Keep the old close behind a setting (recommended)

`qqq_spread_hold_to_expiry` (env `QQQ_SPREAD_HOLD_TO_EXPIRY`, following the `qqq_spread_*`
convention) = `true` by default. Setting it to `false` restores the 15:50 / 15:55 close
without a code change. **Recommended**: the close path exists and is tested, and the user
can revert in one settings change if pin days prove costly. The change takes effect only
after a restart, and restarts are barred 09:30–16:00 ET, so **there is no same-day revert**:
a revert applies from the next trading day at the earliest. The cost is two
paths to keep tested. One runner flag gates `do_final_close`, the 15:55 last resort and
the watcher's close re-pricing; the 15:55 held note and last-resort branch are gated, not
deleted. The test helper keeps `hold_to_expiry=False` by default so the existing close
tests keep pinning the old path, and new tests run with it on: OTM, ITM, pin and the band;
a full and a one-leg 15:45 liquidation (closed the same day, no false alert); Pause, Stop
and Kill; a restart before and after 16:04; a half day (13:04).

### 7. The backtest follows the same rule (BACKEND, backtest code only)

The user asked for the QQQ backtest to match. Each replayed day holds the spread to the close
and settles at that day's **QQQ close**: the latest QQQ minute close at the session close
(16:00, or 13:00 on a half day), within a 15-minute window; with no such close the row is
`unresolved`. A spot exactly at the short strike counts as out of the money.

- **both legs OTM:** the credit is kept (closing debit 0), `exit_method` = `expiry`;
- **both legs ITM:** the max loss (closing debit = the $1.00 width), `exit_method` = `expiry`;
- **between the strikes (a pin day):** the closing debit is the short leg's **intrinsic value
  at the close** (QQQ close − strike for calls, strike − close for puts), as if the assigned
  shares were closed at the close price; `exit_method` = `expiry_pin`.

The CSV header is unchanged, so older files still parse; the report adds
`summary.pin_days` and `pin_dates`. **Fees:** two fills instead of four (the entry's buy and
sell, with the FINRA TAF); expiry and assignment add nothing. The new series is
`first-hour-hold-to-expiry` (`daily_hold_to_expiry.csv`), listed first so the UI shows it;
the old 15:50-close series keeps its id (`first-hour-alpaca-zero-spread`) and CSV for
comparison.

**Where live and backtest can differ (documented, not modelled):**
- **Pin days:** live shares are held overnight and closed by Alpaca or the user the next
  session, so the real P&L includes the overnight move; the backtest assumes a close-price
  exit, and models **no stock fees** for closing the delivered shares.
- **The pin band:** live treats a strike within the band of the close as a pin (section 2);
  the backtest classifies by the close alone.
- **Alpaca's 15:45 liquidation** (section 3) closes many near-money live days at market
  before 16:00; the backtest doesn't model it.

### 8. Shares after a pin day: hands-off (the user's decision)

The user: "i won't have that much funds so, broker will liquidate immediately", and later
"at any cost my broker will not assign me shares, they will liquidate all the shares
immediately because i won't have that kind of margin in account." **The app never trades
shares**, with one exception: the kill switch (section 10, F). It relies on Alpaca: its 15:45 option liquidation (section
3), or its own forced liquidation of an assignment the account can't carry. The app must:

- **alert clearly** on any `shares_open` (at 16:04 for a pin, and when the reconciler books the
  delivery);
- **book whatever Alpaca does.** Today only a tagged close nets delivered shares out of the app
  ledger (`expiry.CLOSE_SHARES`: "an untagged close ... leaves the app ledger out of step"),
  so a broker-forced share liquidation is **not** booked yet. This ADR adds that path, a
  build requirement (QQQ LIVE, with BACKEND for the ledger):
  1. **How it shows up:** a QQQ stock order with no `tsys-` tag, and its FILL activity (or
     activities, for a sale in parts), after the delivery.
  2. **Matching (QQQ LIVE's rule, failing closed):** all of
     - fills after the delivery (the evidence's assignment time), on the side that reduces
       the lot;
     - their quantities sum **exactly** to the lot;
     - afterwards the account's QQQ position equals what the app ledger expects without the
       lot (flat in QQQ when the app holds nothing else).

     - **and the order carries Alpaca's liquidation / broker-origin marker** (the same kind
       of marker the ledger uses for broker option closes, #52).

     A plain untagged sale, including a same-size sale by hand in the Alpaca UI, is **not**
     booked as the liquidation (the user's decision): the app alerts and leaves the session
     `shares_open` for a human to resolve. QQQ shares held by another tool on the shared
     account make the position check fail, so the app books nothing and alerts (fail
     closed).
  3. **Booking:** the share `TradeRecord` is closed at the matched fills' quantity-weighted
     price; the session moves from `shares_open` to `settled`, with realized P&L = the
     options' P&L + the shares' P&L, less fees, and the reason "shares liquidated by
     Alpaca"; one alert says what was booked.
  4. **Ledger (BACKEND):** the matched fills count as closing the delivered shares, keyed on
     the expiry evidence's `stock_trade_id` and the matched order ids, so recovery and the
     kill switch agree, as the ledger counts broker option closes (#52).
  5. **A lot closed partly by Alpaca and partly by the kill switch** (the user, via the PM,
     2026-12-19): when Alpaca's broker-origin fills and the kill's tagged fills on the
     reducing side **together sum exactly** to the lot, it is booked automatically, each
     part at its own prices (`source="alpaca_liquidation"` and `source="kill_switch"`), and
     the session settles. Any mismatch (short, excess, an account position that doesn't
     match) stays alert-only. Built in BACKEND's follow-up to #170; until it merges, the
     interim behaviour is PR C's S13 (alert-only, "book it by hand"). For the build:
     - the account check (S5) still applies after a mixed booking;
     - the kill's fills are allocated by the shared `_allocate`, oldest lot first;
     - realized P&L = the options' P&L + the Alpaca part + the kill part, less fees;
     - each part keeps its own `source` value, so the ledger never counts twice
       (`expiry_adjustments` subtracts only `alpaca_liquidation`; the kill's tagged fills
       already net through the order history).
  6. **Fail closed:** a partial or excess sale, an account position that doesn't match, or
     an unreadable activity feed books nothing and alerts once; the session stays
     `shares_open`.

### 9. The next entry while shares are held: trade normally, alert only

The user considers held shares at the next entry impossible: "at any cost my broker will not
assign me shares, they will liquidate all the shares immediately because i won't have that
kind of margin in account." So there is **no skip logic and no setting for it**: QQQ trades
normally. As a cheap safety net, if a `shares_open` QQQ session (or QQQ shares the app
ledger attributes to the strategy) still exists at the signal, the app sends **one alert per
day naming the held lot**, and enters as usual.

### 10. Review decisions (the user, via the PM, on CODE REVIEWER's points)

- **Pin-day alerting (A, B, C):** a **red dashboard banner** and an alert at 16:04 on a pin
  day, **repeated every morning** while any QQQ shares stay open (a `shares_open` session or
  app-attributed QQQ shares). The alert says the shares may reduce buying power and could
  block the XSP entry on the same account. The app still never trades shares (except the
  kill switch, F).
- **Alpaca already dropped the contracts by 16:04 (D):** if Alpaca's positions no longer show
  the expired contracts while the app ledger still holds the full spread, the day is **treated
  as held**, not the error path: classified from the 15:59 close as in section 2 (credit kept,
  max loss, or a pin per the table), the provisional P&L booked as there, and the morning
  reconciler confirms or adjusts. **Before** treating it as held, the runner checks Alpaca's
  activities for liquidation fills on those legs since 15:44: if there are any, it is a late
  broker close and is booked through `_book_broker_liquidation`, not with a provisional
  figure (CODE REVIEWER).
- **Kill switch between 15:44 and 16:00 on a held day (E):** it flattens at market at once.
  That is intended: the kill switch is the emergency button, even at the most expensive
  moment of the day.
- **Kill switch with assigned QQQ shares (F; the user, via the PM, 2026-12-17):** the kill
  switch **does** close the delivered QQQ lot at market. This is the only exception to "the
  app never trades shares", and only when the user presses Kill.
  - **Direction:** sell if the lot is long (a put pin), buy to cover if it is short (a call
    pin).
  - **Quantity:** only the app-attributed lot (the expiry evidence's `stock_trade_id` / the
    ledger's quantity), never the account's whole QQQ position: other tools' QQQ shares on
    the shared account are never traded.
  - **Timing:** delivered shares appear the next morning, so a kill may come before the open
    or after hours. **Out of hours the kill sends no share order** (2026-12-18, the PM, from
    CODE REVIEWER's finding: a queued order plus Alpaca's own liquidation at the open could
    close the lot twice). It records a **pending share close**, persisted so it survives a
    restart. At 09:30:05 ET on the **next trading session** (after a weekend or holiday,
    the next session's open, not the calendar day's) it first re-checks that the lot is
    still `shares_open` and app-attributed, re-reads Alpaca's position, and sends a market
    DAY order for only what is still open, or nothing if the lot is already flat. The
    kill's report and alert say the close is pending until the open. In market hours it
    sends the order at once.
    This removes the overlap between a queued order and Alpaca's liquidation at the open.
    It doesn't remove every race: Alpaca's forced sale can still land after 09:30:05, or in
    the same seconds as an in-hours kill. Any remaining double close is caught by PR C's
    double-close alert (#168, row S14). Optionally, the 09:30:05 send also checks that
    Alpaca has no working broker-origin QQQ order before sending.
  - **Booking:** the order is app-tagged, so §8's broker-marker matcher doesn't apply.
    BACKEND's flatten code books it through the ledger, keyed on the `stock_trade_id` and the
    sale's order id, as a stock fill with `source="kill_switch"`: the share `TradeRecord`
    closes at the fill price, and the session moves from `shares_open` to `settled` with the
    options' and the shares' P&L. Once settled, the §10 morning alert, the red banner and the
    §9 next-entry alert stop.
  - **A partial fill** (a large lot at market) keeps `shares_open` for the remainder, with one
    alert naming the quantity left.
- **Kill-switch gaps found while planning the build** (BACKEND fixes them in the shared kill
  code; they must merge with or before the hold-to-expiry build, which turns hold on by
  default):
  - **16:00–16:04:** `flatten_all` must defer while the day's row is still `open` between the
    16:00 expiry and the 16:04 classification, and not try to close options that have just
    expired. The kill reports this to the user as "deferred: awaiting the 16:04
    classification", so a deferred kill doesn't read as a failed one. Because the kill stops the QQQ
    worker, the kill path schedules a single **one-shot 16:04 classification** (the PM's
    decision, 2026-12-17), so the pin alert, the banner and the provisional P&L still appear
    that evening.
  - **No unpriced closing of held legs:** `close_open_trades` must not close the leg records of
    an `expiry_pending` day with no price (pnl `None`). Today it would, after any kill between
    the close and the next morning, so the reconciler could no longer book that day. Such
    legs stay open for the morning booking, and the kill reports them as awaiting expiry
    booking (#133).

## Consequences

- Better P&L on days the spread ends OTM (no debit paid to close); the full width lost on
  both-ITM days (as the 15:55 last resort already often did); share risk overnight on pin
  days that Alpaca doesn't liquidate.
- Fewer orders and no 15:50–15:59 close traffic.
- The P&L of a day is provisional from 16:04 until the morning booking.
- Paper fills of Alpaca's 15:45 liquidation are at market; their cost is part of the
  accepted outcome.

## Where in the code (planned)

`qqq_credit_spread/params.py` and `config.py` (`hold_to_expiry`), `runner.py` (skip
`do_final_close` / the last resort when holding; `_after_close` classification for all three
cases, moneyness from the 16:00 close; the provisional +credit booking), `store.py`
(provisional credit), `expiry.py` (eligibility for the new reasons); the frontend card and
panel wording; tests for all three cases, the setting both ways, Pause/Stop/Kill with an
open spread, the 15:45 liquidation day, the broker share-liquidation booking (full, partial,
mismatched, and a same-size hand sale that must not be booked), the kill's share close
(long and short lots, a pending close out of hours sent at 09:30:05 for only what's still open, a partial fill, the alerts stopping
once settled), the repeated morning alert and
the banner, the "contracts already dropped" held case (and its late-broker-close check), and the alert-only check at the next
entry. The backtest (BACKEND): the QQQ replay and
report builder (`scripts/refresh_qqq_backtest.py`, `services/qqq_backtest_report.py`),
with the 16:00 settlement, the pin flag and the kept 15:50-close comparison series.
