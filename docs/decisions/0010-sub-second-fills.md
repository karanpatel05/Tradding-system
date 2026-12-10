# ADR-0010: Sub-second fills for XSP and QQQ

Status: **Accepted.** The final rule is live for both strategies: QQQ in #95, XSP in #103.
**Entry pricing is superseded by [ADR-0016](0016-natural-price-entries.md)** (2026-12-10:
entries at the fresh natural price, floored at the minimum credit). The QQQ close, the
emergency exits and the rest of this ADR are unchanged.
Infrastructure:
- instrumentation, #81 and #87;
- QQQ fast reads, #77;
- explicit open intent, #79 and #111;
- QQQ priming, #109;
- the persistent HTTP client, #112;
- step 7 (the event stream) continues as ADR-0014.

Parked: ADR-0015 would have allowed replace (PATCH) for XSP entry combos, superseding
condition 4 for those only. The user parked it on 2026-12-10 (not pursued; revisit only
if natural entries under ADR-0016 still need many resends), so condition 4 stands. A 2026-12-09 paper test returned 200 in 250 ms and kept the legs, the
quantity and the client id; the in-flight partial-fill case is still unverified.
The user set the goal on 2026-12-08 ("i want both
startegy to fill orders under 1 sec"), relayed by the PM. That accepts the revised order
and the conditions below. On 2026-12-08 the user also chose the pricing: **mid-price
repricing for both strategies** (see "User pricing decisions"). The exact per-strategy
rules come from the XSP and QQQ LIVE sessions.
Date: 2026-12-08 · Supersedes: Codex's draft "Reduce avoidable order-execution latency"
(PR #69) · Plan: [`docs/superpowers/plans/2026-12-08-sub-second-fills.md`](../superpowers/plans/2026-12-08-sub-second-fills.md)

## Context

TRADING MONITOR measured a baseline from the live database on 2026-12-07 (n is small).
Its fill times are when the **app saw** the fill:

| Order | n | Median | Worst | Main cost |
| --- | --- | --- | --- | --- |
| QQQ entry, submit → fill seen | 9 | 16.3 s | 48.2 s | The order is read only at the end of each 15 s reprice window. Even fills at the limit show 15.8–16.3 s. |
| QQQ 15:50 close, submit → fill seen | 6 | 56 s | 247 s | The same 15 s windows, plus a limit that walks from the mid. |
| Iron fly entry (XSP x10 12-03 to 12-07; archived SPY x1 11-30 to 12-02), signal → combo fill | 6 | 11.9 s | 21.8 s | About 10.3 s per missed combo attempt (4 s working, cancel-confirm, 5 s reprice). 4 of 6 entries needed 2–3 attempts. |
| Iron fly app stop (4 SPY, 1 XSP), trigger → fill seen | 5 | 0.52 s | 5.05 s | Already close to the goal. |
| XSP broker stop-limit | 3 | 0.29 s | 0.33 s | XSP session, from Alpaca's records and OPRA prints: filled 0.19–0.33 s after the first print at or over the stop price, at +0.00 to +0.03 over the 1.5× level. **Alpaca triggers option stops on trade prints, not the ask.** The app sees the fill only on its 5 s readback. |

Before the change, nothing records request durations or Alpaca's own timestamps.

Codex's draft (#69) proposed infrastructure only. The daemon's fast-fill spec
(`live_system_maintenance`, 2026-12-02) showed that a sub-second fill also needs a price
that can be filled immediately. The ARCHITECT's comparison of the two is in the team's
shared notes (`architect-adr0010-vs-fast-fill.md`).

## Decision

### Goal and the definition of "fill time"

- **Order fill time** = Alpaca `filled_at` − Alpaca `submitted_at` for an order the app
  sends. If an order fills in parts, `filled_at` is when it became fully filled.
- **Action fill time** = Alpaca `filled_at` of the fill that completes the action, minus
  the app's **decision time**:
  - an entry: the moment the signal and guards pass, just before the first order's
    durable intent;
  - a close: the scheduled close moment the runner acts on;
  - an app stop: the moment the stop is confirmed.

  It includes any reprices and replacement orders.
- **Broker stop fill time** = Alpaca `filled_at` − the time of the first OPRA trade print
  at or over the stop price. Alpaca triggers option stops on prints, not quotes. A
  resting stop's `submitted_at` is hours earlier, so it can't be used.
- **Goal:** for each order type (QQQ entry, QQQ close, XSP entry, XSP stop), action fill
  time **p90 ≤ 1.0 s over the first 20 actions after the change**, on days with
  two-sided quotes. The user may tighten this. Reported separately, and not part of the
  1 s:
  - schedule → decision (signal readiness);
  - fill → app detection (target ≤ 0.5 s);
  - depth shortfalls (size at the touch smaller than the order).

### Build order

The infrastructure changes no prices. Each pricing step needs its own user decision.

1. **Instrumentation (task 1).** Per order, record:
   - decision time, intent time, POST start and end;
   - Alpaca `submitted_at` and `filled_at`;
   - the leg quotes, with bid and ask **sizes**, at send;
   - the limit, and its distance from the mid.

   Also log per-request durations and 429 counts. All of this stays read-only.
2. **QQQ fast order-status polling.** A first check about 0.15 s after submit, then every
   0.3 s for 3 s, then every 1 s. The 15 s reprice cadence and the deadlines are
   unchanged.
3. **XSP faster observation.** Executor polls inside the working window at 0.15–0.3 s.
   A resting broker stop is read every 0.5 s while its leg's quote is near the trigger,
   and every 5 s otherwise.
4. **Quote priming.**
   - XSP: subscribe the at-the-money band and spot at about 09:44.
   - QQQ: subscribe a ±4-strike band at about 10:29, plus a bounded wait for the first
     10:30 candle that falls back to today's path.
   - The completed-bar rule stays.
4b. **No ledger scan on opening combos.** Today `orders.submit_combo_order` pages the
   whole order history (`app_net_positions()`) on every submit, to choose open or close
   per leg. A caller that knows it is opening passes `position_intent="open"`; the XSP
   entry always opens. Then the scan is skipped, while the gate, paper lock, observer
   check and durable intent stay exactly as today. Callers that don't pass it
   (unwinds, closes, the kill switch) keep the ledger check. It ships in BACKEND's own
   PR, because it changes behaviour.
5. **Persistent Alpaca HTTP client.** It saves the TLS handshake on every request, which
   matters against a 1 s budget.
6. **Pricing, per the user's decisions below:** mid-price repricing for the XSP entry,
   the QQQ entry and the QQQ close.
7. **`trade_updates` listener.** Only if steps 1–6 leave a measured detection gap. Its
   first use: an event for a resting XSP broker stop **wakes an immediate REST readback
   of that order**, and the fill is booked from the readback, never from the event
   payload (condition 2). Today the app sees a broker-stop fill only on its 5 s
   readback. On 12-04 and 12-08 the backstop fired after Alpaca had already filled,
   and its cancel got a 422. A prompt readback would stop that needless firing.
8. **Ledger read reuse.** Only if measured. It must hold one complete paging pass and
   keep #52's time-ordered replay of broker closes.

### Final rule: the exact mid until filled (the user, 2026-12-08; supersedes everything below)

The user set the final rule on 2026-12-08, relayed by the PM. It replaces "Revised
pricing" and "User pricing decisions" below, which stay as the record of earlier
choices.

- **Entries (XSP entry and QQQ entry):**
  - always the **exact fresh mid**, with no concession, refreshed every second until
    filled or **15:00 ET**;
  - **no skipped days**: XSP's 120 s entry window and QQQ's 10:40 cancel are removed;
  - XSP's sizing and maximum loss stay as fixed at the 09:45 signal.
- **QQQ close:** the fresh mid every second from 15:50, never above the $1.00 width cap.
  The 15:55 last resort (takeable debit, capped at $1.00) is unchanged.
- **XSP stop close:** at the fresh mid every second until filled, with no price cap. See
  ADR-0011 for how it works alongside the resting broker stop.
- **Emergency exits stay immediate** at the takeable price (the user: "Keep them
  immediate"): the kill switch, the daily-loss flatten and the pre-close flatten.
- **Rounding of a mid that isn't on the tick:**
  - an entry credit rounds **up** to the cent (combos trade in pennies);
  - the QQQ close debit rounds **down**;
  - an XSP single-leg stop close rounds **up** to the next tick ($0.05 from $3.00).
    That is consistent with "no price cap", and the order can fill.
- **Rate guard (decided by the PM):**
  - read the mid every 1 s;
  - cancel and resend only when the limit changes by at least 1¢, and for QQQ at most
    every 3 s (`min_replace_seconds = 3`);
  - back off on 429s; a 429 is never an order outcome;
  - every resend is cancel, confirm, resend: no PATCH, one order at a time, remainder
    only.
- **What is fixed and what is re-checked over the window** (CODE REVIEWER, S2). These
  are the build's defaults; the user can change them.
  - **Strikes are fixed at the signal**, and are not re-centred. Over hours, a fly whose
    body has moved away from spot becomes a directional trade (see the consequences).
  - **The quote guards apply to every resend:** the freshness wait, `max_leg_spread`,
    and the min-credit floor (QQQ 0.02). `entry_max_drift` stays off, as the user chose.
  - **A restart mid-window** cancels the working order and doesn't re-enter that day
    (`_resume_entry`: "never re-enters"). Under a window up to 15:00 that rule now covers
    hours, not seconds. A restart is a SYSTEM MAINTAINENCE action outside 09:30–17:05 ET,
    so it should not happen inside the window.
- **Accepted risk: a late fill may exceed the sized maximum loss** (CODE REVIEWER, S1;
  the user decided on 2026-12-08: "keep trying to fill at mid prices every sec at same
  quantity"). A fly's real
  maximum loss is (wing − credit) × qty × 100, and a credit spread's is
  (width − credit) × qty × 100. If the mid credit shrinks over the hours, a position
  sized at the signal fills with more risk than its fund allowed. For example, a wing of
  10 with a credit of 3.30 at 09:45 is 6.70 a fly; a credit of 1.50 at 14:30 is 8.50 a
  fly, about 27% over. **There is no quantity re-cut:** the entry keeps the quantity
  sized at the signal (remainder only), and the maximum loss may exceed the sizing.
- **Settings the build changes:**
  - XSP: `xsp_fly_entry_grace_seconds` (today 120) becomes an entry deadline of
    15:00 ET, and `max_entry_concession` becomes 0;
  - QQQ: `qqq_spread_grace_minutes` (today 10) becomes a deadline of 15:00 ET, and the
    concession schedule becomes 0 only.
- **Accepted consequences:**
  - **Directional drift.** With strikes fixed at the signal, a late fill can open a fly
    whose body is far from spot, or a spread on a first-hour signal hours later.
  - **Late entries.** An entry can fill at any time up to 15:00, with the fly sized at
    09:45 and the QQQ spread sized from that morning's snapshot. It may enter hours
    after its signal, on a different market. Under the earlier rules those days would
    have been skipped.
  - **Speed is not guaranteed.** A limit at the exact mid fills only when someone takes
    it. On past data no XSP first try at the mid ever filled, so entries may rest for a
    long time. The sub-second goal will be measured, not assumed.
  - **XSP stop close.** A mid-only close may take longer to fill in a fast market (see
    ADR-0011).

### Revised pricing: mid, then at most 0.02 (superseded by "Final rule" above)

The user decided on 2026-12-08 (second decision), relayed by the PM: "both strategies
should do order execution on mid prices … refresh every 1s for 5 times then start with
mid -0.01, 0.02". This **replaces** the XSP 0/0.05/0.10 and QQQ 0/0.02/0.05/0.10 ladders
in "User pricing decisions" below; that section stays as the record of the earlier
choice.

- **Rule (XSP entry, QQQ entry, and the QQQ 15:50 close as the debit mirror):**
  - tries 1–5 at the **current mid**, from a fresh quote;
  - try 6 at mid ∓ 0.01;
  - try 7 onward at mid ∓ 0.02, re-priced to the fresh mid, until the deadline.

  Rounding: an entry credit always rounds **up** to the cent and a close debit always
  rounds **down**, including on tries 1–5 when the mid itself is off the cent (a credit
  mid of 3.235 is sent as 3.24). Rounding is therefore never against us, and the
  concession **never exceeds 0.02**. Each try rests 1 s; every price
  change is cancel, confirm terminal, then resend. No PATCH, one order at a time,
  remainder only.
- **Deadlines.**
  - XSP: the 09:45 signal + 120 s grace. With no try-count cap, the deadline bounds
    it. Then it skips the day ("not filled within 0.02 of mid"), and a partial fill
    trades its quantity.
  - QQQ entry: cancel at 10:40.
  - QQQ close: from 15:50, never above the $1.00 width. **The 15:55 last resort is
    unchanged**: takeable debit, capped at $1.00.
- **Unchanged:**
  - the quote guards and min_credit;
  - XSP's 09:44 priming, its drift guard (off), and its broker stop-limits and
    backstop;
  - the QQQ $1.00 close cap;
  - the instrumentation.
- **Request rate (decided by the PM on 2026-12-08; it keeps the user's prices).** Tries
  1–7 are literal, at 1 s each, for both strategies. In the hold phase:
  - **QQQ** replaces at most every 3 s (`min_replace_seconds = 3`);
  - **XSP** resends only when the fresh limit moves by at least 1¢.

  Background, for the record: Holding
  at −0.02 with a literal resend every try costs about 140 requests a minute (XSP over
  its 120 s) to about 240 a minute (QQQ, worst case). Alpaca's account limit is about
  200 a minute, shared with the dashboard. #81's live counters show 0 × 429 and round
  trips of 230–500 ms.
  - Both strategies keep a resting order when the re-priced limit is unchanged (no
    churn).
  - QQQ LIVE proposes `min_replace_seconds` = 3 s during the hold, with one status read
    per 1 s window.
  - The ARCHITECT recommends the same for XSP: re-read every 1 s, and resend only when
    the fresh limit moves by at least 1¢. That's the same price rule with far fewer
    requests, and it keeps the order's queue position.
  - A 429 is always a failed read, retried with backoff, never an order outcome.
- **Accepted consequence: fewer fills.** A day whose mid-to-takeable gap is above
  0.02 fills only if the quote comes to the order.
  - **XSP:** in Alpaca's records of past XSP entry tries, all 6 first tries at the mid
    missed. The old ladder never tried 0.01–0.02, so there is no data at those prices.
    The smallest filled concession, inferred from the limit and the try number, was 0.05.
    XSP may skip many days; the XSP PR shows it per day.
    **The user confirmed "Keep 0.02 for XSP"** after seeing that none of the last 4
    entries would have filled within 0.02.
  - **QQQ:** the gap is usually 0.01–0.03. In QQQ LIVE's replay, 12-07 likely wouldn't
    have filled.

### User pricing decisions (2026-12-08, first decision; superseded by "Revised pricing" above)

- **XSP entry.** In the user's words: "change limit from o.30 to 0.10 and to fill quickly
  always use mid price and chnage mid price if not filled quickly".
  - The maximum concession from the mid drops from $0.30 to **$0.10**.
  - Every attempt is priced at the **current mid**.
  - If an attempt doesn't fill quickly, it is cancelled (cancel confirmed, any racing
    fill booked) and resent at the **recomputed mid**, within the $0.10 bound.
  - The marketable-limit option (natural − $0.05) was **not** chosen.
- **QQQ entry (10:30) and close (15:50).** The user chose "QQQ entry and close": the
  same rule (current mid, quick reprice, at most $0.10 concession).
  - The close **keeps the $1.00 width cap**.
  - The close no longer walks from the mid toward the marketable price over 10 minutes.
- **Exact rules.** Each strategy session states its rule and its replay results in its PR.
  - **XSP (from the XSP session, 2026-12-08; built in PR #84):**
    - Try n is priced at the **recomputed live mid** credit minus min(0.05·n, 0.10),
      **rounded up to the cent** (toward the mid), so the concession never exceeds
      0.10. The concession goes 0.00, 0.05, 0.10, then stays at 0.10 off each new mid.
      Spread and freshness are re-checked on every try.
    - Each try rests 1.0 s (read at about 0, 0.5 and 1.0 s), then cancel-confirm. Any
      partial fill is booked, and the next try goes out at once, for the remainder
      (X2: a 1 s window and no pause).
    - **Never more flies than sized** (the user's addition): each try asks only for the
      unfilled remainder, and an over-fill report halts the strategy.
    - A stale quote waits 0.25 s and doesn't count as a try.
    - It gives up and skips the day at the first of: 20 tries, the 120 s entry grace,
      or a pause. No order is left resting after a skip. A partial fill trades the
      filled quantity.
    - **Declined by the user (2026-12-08, "No guard"):** the XSP session's proposed rule
      to skip the day if the mid falls more than 0.30 below the signal's mid. If the
      parameter is kept in code, it is off by default.
    - Quote priming at 09:44 waits for a fresh spot tick (also built in #84).
    - **Still open:** reading back resting broker stops every 1–2 s instead of every
      5 s (task 3). It's a small follow-up after #84; with the order-update listener it
      becomes an event-woken REST readback.
    - Each try passes #79's explicit open intent once #79 merges. Until then, each try
      also runs the full ledger scan.
    - Alpaca's records of all 18 XSP combo orders show every fill 0.06–0.96 s after
      submit (one at 2.93 s), and every miss unfilled for the whole window. Expected
      time from signal to fill is about 1.5–3 s, against today's median of 11.9 s.
  - **QQQ (from QQQ LIVE, 2026-12-08; builds on #77's fast polling).** The user
    confirmed that the entry and the close both stay on the mid rule, declining the
    natural-credit entry even at its measured cost of about $0 per spread.
    - **Pricing.** Try k uses the current mid from a fresh quote, with a concession of
      **0.00, 0.02, 0.05, then 0.10** for every later try. The user first chose
      0 / 0.02 / 0.10 on 2026-12-08, because QQQ's usual gap from mid to takeable is
      0.01–0.03. They then added the 0.05 step after QQQ LIVE's replay: on 3 of 10 days
      the gap was 0.025–0.03, so 0.02 missed and the next try conceded the full 0.10.
      With 0.05 those days fill at mid − 0.05: about −0.001 to −0.005 per spread
      against today, instead of −0.016 to −0.020, for about 1.3 s more on those days.
      XSP keeps 0 / 0.05 / 0.10.
      - Entry limit = mid credit − c, rounded up to the cent; never below min_credit
        (0.02).
      - Close limit = mid debit + c, rounded down to the cent, clamped to [0.01, 1.00].
      - Rounding only moves toward the mid, so the concession never exceeds 0.10.
    - **Quick phase.** One 1.0 s try per step (0.00, 0.02, 0.05, 0.10;
      `quick_tries = 4`), with reads at 0.15, 0.45, 0.75 and 1.0 s. A miss means cancel,
      confirm, fresh quote, resend. QQQ LIVE's replay gives 0.9–2.8 s to fill.
    - **Slow phase.** One try every 15 s at the current mid ∓ 0.10, read 0.15→0.3→1 s.
      The order is replaced only when its limit moves by at least 1¢. A missing quote
      means no reprice.
    - **Deadlines.**
      - Entry: cancel at 10:40, as today; a partial fill is kept.
      - Close: from 15:50 on the mid rule. At 15:55 the close switches to the last
        resort below and is watched to the bell. The pin-risk alerts at 15:55 and 15:59
        stay.
    - **Close walk dropped.** The 10-minute walk toward the takeable debit is no
      longer used. Between 15:50 and 15:55 the close stays on the mid rule ("always use
      mid"). The 15:55 last resort handles a near-the-money spread that is still open
      at that point.
    - **15:55 last resort: decided by the user on 2026-12-08 ("Yes, build it").** From
      the 15:55 close deadline, a spread still open is closed at the takeable debit
      (short ask − long bid), capped at $1.00. Expiring with both legs in the money
      costs exactly $1.00 anyway, so this caps the loss and removes pin risk.
      - It still follows the one-order-at-a-time, cancel-confirm-resend and no-PATCH
        rules.
      - It can still not fill when the takeable debit is above $1.00 (deep in the
        money; it expires at the same cost) or when the long leg has no bid (it
        expires worthless).
    - **Budget.** About 25 requests in about 5 s once per action, then about 75 a minute
      or fewer, within the shared 200 a minute.
- **Accepted trade-off: speed for price.** A limit at the mid fills only when someone
  takes it, so **under 1 s is not guaranteed**. It will be measured against the goal
  (task 1, TRADING MONITOR). The $0.10 bound can leave an order unfilled when the mid
  moves away, or on a wide book.
- **Deep in the money (QQQ close).** When the mid debit is itself above $1.00, the
  cap wins over the mid rule. The close is sent at $1.00 and rests there, so the $0.10
  bound has no effect. If the debit never comes inside the cap, the spread expires with
  both legs in the money, which costs the same as closing at $1.00 (12-02).
- **Accepted risk (QQQ close).** A mid-priced close may not fill before Alpaca's own
  expiration liquidation at 15:45 ET. Overview §5.1 covers how the app books that
  liquidation. It also may not fill at all when the takeable debit stays above the
  $1.00 cap, or when the long leg has no bid. Expiring is then the outcome, as today.

### Invariants (conditions of acceptance)

1. **Single trader (#42).** Fast loops, priming and any listener run only inside
   `_trader_services()`, after the lock is taken. They never run in observer mode, and
   only with routing on and Alpaca keys set (so not in the preview or in tests). A
   listener stops before the lock is released.
2. **Events are wakeups only.** No fill, booking or position change ever comes from an
   event payload. REST readback of the app's own tagged orders, plus #52's broker-close
   rules, stays the only source of truth.
3. **Every request keeps its guards.**
   - `trading_base()` (observer check and paper lock) and `headers()` are evaluated on
     every request.
   - Writes get no retries beyond connect-phase failures.
   - A failure on a reused connection after the request may have been sent is an
     **uncertain write**. It goes through the client-id lookup and is never resent.
   - The client is created lazily per event loop (scripts use `asyncio.run`), with a test
     hook or reset so tests that patch `httpx.AsyncClient` keep working.
   - Order traffic gets capacity that dashboard reads can't use up.
4. **Never replace (PATCH) an order.** A replacement may lose the `tsys-` tag, and its
   fill would then disappear from the ledger. Every reprice is: cancel, confirm, book any
   fill that raced the cancel, then a new tagged order.
5. **Request budget.** Fast polling is capped per working order. 429s are counted (task
   1) and treated as a failed read, never as an order outcome. Alpaca's limit on
   concurrent `trade_updates` connections per account must be verified before step 7.
6. **Unchanged safety rules:**
   - a durable intent is written before every POST;
   - the quote freshness and stub-quote guards stay;
   - XSP's 1 s stop confirmation stays (the 2026-11-25 stub stop);
   - XSP never sends a market order;
   - QQQ's close stays capped at the $1.00 width;
   - the kill switch stops the workers and cancels the app's resting orders before any
     close.

   Changing any of these is a new user decision, not part of this ADR.

## Consequences

- The infrastructure alone (steps 1–5) brings QQQ detection from about 15 s to under
  0.5 s, and XSP's attempt overhead from about 10 s down toward 1–2 s. **It does not by
  itself make fills happen in under 1 s.** A limit at the mid can rest for many seconds
  whatever the app does.
- The user chose mid-price repricing over immediately fillable prices. Entries and
  closes therefore reach under 1 s only when the mid is taken quickly. The measured
  history: first QQQ mid limits filled in 1.0–7.3 s on half the days, and most XSP
  entries missed at the mid. The faster reprice cadence and detection shorten each miss,
  and task 1 measures how close this gets to the goal. If it falls short, the
  immediately fillable options stay on the decision sheet for the user to revisit.
- **QQQ closes can't all be fast under the $1.00 cap.** 0 of 8 worked closes filled in
  under 1 s. About half are bound by the cap, or by a long leg with no bid, by
  construction. Keeping the cap means those closes keep resting or expire.
- **Size is a hard limit on the goal.** At 50+ QQQ spreads or 10 XSP flies, the size at
  the touch may be smaller than the order. Then only part of it fills at the touch, and
  the rest needs more concession or more time. Task 1's quote-size logging shows how
  often that happens.
- **XSP stops already meet the goal:** broker stop-limits fill 0.19–0.33 s after the
  triggering print (n=3). On 12-04 and 12-08 Alpaca filled 1.6 s and 1.0 s before the
  app backstop even decided. Keep the design: the broker stop is primary, and the
  ask-based app backstop covers print droughts, where the ask runs past the level with
  no trades. An app backstop stop can't be under 1 s from its *first* trigger quote,
  because of the 1 s confirmation guard. After a gap past the cap, its capped limit
  isn't sub-second either (decision X3). Both are deliberate safety costs.
- More GET requests to Alpaca, bounded by condition 5.
- **Explicit open intent (step 4b) moves a check to the caller.** A caller that wrongly
  claims "open" on a leg the app holds the opposite way gets no ledger safety net.
  **It is unverified that Alpaca rejects that.** What has been observed is a
  `buy_to_close` refused while flat. If Alpaca accepted a wrong `*_to_open`, it would
  add to the opposite position instead of closing it. So the 4b PR must do one of two
  things:
  - verify the rejection on paper and pin it;
  - or keep a cheap guard instead of the full scan: one `GET /v2/positions` read for the
    combo's symbols, falling back to the full ledger check if the account holds any of
    them.

  Only callers that are always opening (the XSP entry) may pass the intent, and that
  contract is pinned by tests.

## Where in the code (planned)

- `backend/app/broker/alpaca_client.py`: client lifecycle and request timing;
- `broker/orders.py` and `engine/order_store.py`: per-order timestamps;
- `strategies/qqq_credit_spread/runner.py`, `broker.py`, `feed.py`;
- `strategies/iron_fly/alpaca_executor.py`, `runner.py`, `feed.py`;
- `tastytrade/streamer.py`: quote sizes;
- the tests next to each.

See the plan for owners.
