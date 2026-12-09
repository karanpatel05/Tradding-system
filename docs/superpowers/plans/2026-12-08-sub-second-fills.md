# Plan: sub-second fills for XSP and QQQ (ADR-0010)

Owner: ARCHITECT · Date: 2026-12-08 · Base: `origin/main` 043e6f9
Design: [ADR-0010](../../decisions/0010-sub-second-fills.md)

Sources:
- TRADING MONITOR's baseline of 2026-12-07 (`order-latency-baseline-2026-12-07.md` in
  the team's shared notes). Its times are when the app saw each fill.
- QQQ LIVE's analysis, 2026-12-08: 10 sessions, with Alpaca's own submit-to-fill times
  from paper order records (read-only) and the entry quotes saved at the signal.
- The XSP session's analysis, 2026-12-08: the four 10-fly entries on Alpaca (12-03,
  12-04, 12-07, 12-08) plus 11-25.

The goal and the definition of "fill time" are in ADR-0010. This plan covers three things:

- what each order type needs to fill in under 1 s;
- the pricing decisions only the user can make;
- who builds what, in which order.

## 1. What each order type needs

**Infrastructure** removes app delay and changes no price. **Pricing** decides whether
the broker fills immediately.

### QQQ entry (10:30, $1 vertical, today's limit is the mid, re-priced every 15 s)

| | Today | After infrastructure | After pricing |
| --- | --- | --- | --- |
| Detection | Up to 15 s (median 16.3 s seen) | ≤ 0.3–1 s (fast polling) | same |
| Fill (Alpaca's times) | The first mid limit filled in 1.0–7.3 s on 5 of 10 days. On the other 5 it needed 1–2 reprices (about 18–37 s). The only sub-second fills were limits at or through the natural credit (0.04 s, 0.89 s). | Unchanged: fill speed is set by the limit price | Under 1 s at the natural credit on paper. **Paper fills ignore displayed size**; at 52 lots with real money the order would likely walk the book. |
| Needs | – | Tasks 1, 2, 4 (QQQ band), 5 | Decision Q1 |

### QQQ 15:50 close (today: walks from the mid toward ask − bid over 10 min, capped at $1.00)

| | Today | After infrastructure | After pricing |
| --- | --- | --- | --- |
| Detection | 15 s windows (median 56 s seen) | ≤ 0.3–1 s | same |
| Fill (8 closes the app worked, 11-24 to 12-08) | 0 of 8 under 1 s. 2 filled within about 5 s (cheap out-of-the-money closes). 2 took 1–4 minutes (near the money). 2 took 21–231 s (deep in the money, bound by the cap). 2 never filled: one deep ITM with the cap, one with no bid on the long leg. | Unchanged | Immediate only where the takeable debit is **at or below $1.00** and the long leg has a bid. **About half of closes can't be fast under the cap by construction.** |
| Needs | – | Tasks 1, 2, 5 | Decision Q2 |

Note: from 15:45 on near-the-money days, Alpaca's own expiration liquidation often closes
the spread before 15:50 (ADR overview §5.1). The pending "option B" (staged close from
15:40) is a separate user decision.

### XSP entry (09:45, 4-leg combo, starts at the mid credit, concedes $0.05 per attempt up to $0.30)

The baseline's "iron fly entry" rows include three archived SPY x1 sessions (11-30 to 12-02). The XSP-only figures come from the XSP session's analysis of the four x10 entries.

| | Today | After infrastructure | After pricing |
| --- | --- | --- | --- |
| Pre-signal | 1.5–3.9 s waiting for quotes | about 0 (priming at 09:44) | same |
| Per missed attempt | About 10.3 s: 4 s working, polled every 0.5 s, then cancel-confirm, then a 5 s reprice pause | Observation 0.15–0.3 s. The window and pause lengths are policy, so see X2. | – |
| Fill | The mid sat 0.07–0.12 above the natural (0.18 on 11-25). Most entries needed 2–3 ladder attempts. Booked fills were 3.93, 4.05, 4.33, 3.32 and 6.13; Alpaca usually fills a cent or so better than the limit. | Unchanged by infrastructure | Under 1 s with a marketable limit at or below the natural (proposed: natural − $0.05). Paper fills at the natural or better. |
| Needs | – | Tasks 1, 3, 4 (XSP band), 5 | Decision X1 or X2 |

### XSP stops (each short leg: Alpaca stop-limit at the stop − $0.10, limit capped; the app's guarded stop is the backstop)

| | Today | After infrastructure |
| --- | --- | --- |
| Broker stop-limit | **Already under 1 s:** filled 0.19–0.33 s after the first OPRA print at or over the stop, at +0.00 to +0.03 over the level (n=3, XSP session from Alpaca's records). Alpaca triggers on prints, not the ask. On 12-04 and 12-08 it filled 1.6 s and 1.0 s before the app backstop decided; the backstop's cancel then got a 422. | Booking from the 5 s readback is replaced by a 1–2 s readback, or by an order-update event that **wakes an immediate REST readback of that order** (about 0.1 s). The fill is booked from the readback, never from the event payload (ADR-0010 condition 2). Then the backstop doesn't fire after a broker fill, with no spurious warning and no cancel/422 round trip. Safety is unchanged: the cancel is already confirmed before any close. |
| App backstop | Median 0.52 s from trigger to fill seen (n=5); the worst case was 5.05 s, when the first limit didn't fill | Unchanged. Its 1 s stub-quote confirmation stays, so a backstop can't be under 1 s from its first trigger quote. **After a gap past the cap, its capped limit (never a market order on XSP) isn't sub-second.** |
| Needs | – | Tasks 1 and 3: readback every 1–2 s, or the order-update stream. **The broker stop is the sub-second path.** Only the backstop after a gap needs a pricing decision (X3). |

## 2. Pricing decision sheet (for the user; the ARCHITECT does not decide these)

**Final rule (the user, 2026-12-08), superseding both decisions below:** entries at
the exact fresh mid every second until filled or 15:00 ET, with no skipped days; the QQQ
close at the mid from 15:50 with the $1.00 cap and the 15:55 last resort; the XSP stop
close at the mid with no cap, the broker stop unchanged; emergency exits immediate. See
ADR-0010 "Final rule" and ADR-0011.

**Superseded the same day by a second user decision:** every try at the current mid
five times, then mid ∓ 0.01, then mid ∓ 0.02 held to the deadline, never more than 0.02,
for the XSP entry and the QQQ entry and close. The QQQ 15:55 last resort is unchanged.
See ADR-0010, "Revised pricing". The rest of this section records the first decision.

**The user decided on 2026-12-08:**
- **XSP entry:** every attempt at the current mid, quick cancel-confirm and resend at the
  recomputed mid, maximum concession **$0.10** (was $0.30).
- **QQQ entry and close:** the same mid rule, with the close's **$1.00 cap kept**.
- **Not chosen:** X1a (marketable) and Q1a (natural). The user confirmed the QQQ entry
  stays on the mid even at Q1a's measured cost of about $0.
- **Declined:** XSP's drift guard ("No guard"). If the parameter is kept, it is off by
  default.
- **QQQ 15:55 last resort: yes** ("Yes, build it"). From 15:55, a spread still open is
  closed at the takeable debit, capped at $1.00, to remove pin risk.
- **Approved as infrastructure:** task 4b (explicit open intent skips the per-submit
  ledger scan).
- **Accepted:** under 1 s isn't guaranteed at the mid and will be measured, and a
  mid-priced QQQ close may not fill before Alpaca's 15:45 liquidation.

ADR-0010's "User pricing decisions" section has the details. The exact rules come from
the XSP and QQQ LIVE sessions. The options below are kept as the record of what was
offered, and for a later revisit if the measurements fall short.

The figures come from the strategy sessions' measurements above. Small samples: 10 QQQ
sessions and 5 XSP entries.

### Q1: QQQ entry price

| Option | What changes | Speed | Cost per spread | Backtest | Conflicts |
| --- | --- | --- | --- | --- | --- |
| **Q1a: the natural credit** (short bid − long ask) | The limit becomes the natural instead of the mid | Under 1 s on paper (the 2 natural-priced fills took 0.04 s and 0.89 s) | Compared with the mid, about $0.02 ($2; $1–3), so about $105 a day at 52 lots. **Compared with what the mid-and-reprice policy actually got over 10 days: about $0** (+0.002 per spread net), because the reprices landed at or below the natural anyway, just later. | The QQQ backtest models **zero spread** (mid fills). Rerun it with a 1–2¢ per-leg spread to compare. | It changes the ported "limit = mid" rule, so the parity test with the old runner must be updated. **Unmeasured cost:** 52 lots at the natural with real money would walk the book. |
| **Q1b: mid − 0.01 with a shorter first wait** (for example 3–5 s before the first reprice) | A middle ground | About 1–7 s typical, not reliably under 1 s | Under $1 compared with the mid | Close to today | None |
| Keep today's policy | Mid, re-priced every 15 s | 1–37 s | $0 compared with the mid | Unchanged | None |

QQQ LIVE can replay any option against the stored quotes once you pick.

### Q2: QQQ close price

| Option | What changes | Speed | Cost | Conflicts |
| --- | --- | --- | --- | --- |
| **Q2a: keep the $1.00 cap, send the takeable debit at once** (short ask − long bid, capped at $1.00) | No walk from the mid | Under 1 s only when the takeable debit is ≤ $1.00 and the long has a bid. That's about half of closes; the other half stay slow or expire, as today. | About $1–3 per spread compared with a walk that fills nearer the mid | None. It respects your 2026-12-02 cap. |
| Reopen the cap (for example width + 3¢, as the daemon did) | Pays above the width | Faster on deep-in-the-money days | Up to $3 a spread above today's maximum | **It conflicts with your 2026-12-02 decision.** The ARCHITECT and QQQ LIVE do not recommend it. Expiring with both legs in the money costs the same as $1.00. |
| Keep today's walk | – | Minutes | – | – |

A zero bid on the long leg also blocks a fast close (12-01). Expiring worthless is the
right outcome there. The 15:40 "option B" is a separate decision: it adds ladder time
before Alpaca's 15:45 sweep, but doesn't change the deep-in-the-money math.

### X1: XSP entry price

| Option | What changes | Speed | Cost per fly | Backtest | Conflicts |
| --- | --- | --- | --- | --- | --- |
| **X1a: marketable at natural − $0.05** | The first limit is one tick through the natural instead of the mid. Paper fills at the natural or better. | Under 1 s | About $5 a day compared with the ladder's realized fills (mean +0.05 over 4 days), so about $50 a day at 10 flies, about $1.2k per fly per year. **That $0.05 is roughly the whole backtested margin.** | **It matches the full XSP backtest, which prices entry at the natural** (XSP session). The ladder currently does slightly better than the backtest. | Fits inside the $0.30 maximum concession on every observed day (0.12–0.23 below the mid). If natural − 0.05 is more than 0.30 below the mid on a wide book, skip or fall back to the ladder. |
| **X1b: hybrid** | One attempt at mid − $0.05 resting about 1 s, then marketable | About 1–2 s | Between X1a and the ladder | Between the two | None |
| Keep the ladder | Mid − $0.05·k, up to $0.30 | 0.5–22 s | Best price | Slightly better than the backtest | None |

### X2: XSP miss cycle (infrastructure-like, no price change)

Shorten the working window from 4 s to about 1 s, and drop the 5 s reprice pause to 0.
The confirmed cancel already gates the next order, and only the unfilled remainder is
sent. Same prices, so the same concession as today. It takes a missed attempt from
about 10 s to about 1.5 s. It matters mostly for X1b, the ladder or a wide book; with
X1a there's normally no second attempt. Optionally, confirm the cancel from the
order-update stream, keeping the HTTP readback as the final check. Your OK is needed,
because it changes resting time.

### X3: XSP backstop close after a gap past the cap

Today the backstop uses a capped limit stepped per attempt, and never a market order on
XSP (#43). A sub-second close after a gap would need a marketable or market close, which
brings back the stub-quote risk the cap exists for. **Recommended: keep the cap.** It's
listed so you can see the one stop path that stays slower.

**Not offered:** a wider broker-stop trigger offset (a single noisy XSP print could set it off, and the stub guard watches quotes, not prints), replace/PATCH (ADR-0010 condition 4; also unverified for partial fills
on multi-leg orders), and removing the 1 s stop confirmation (the stub-quote safety
rule).

## 3. Work split and order

| # | Task | Owner | Depends on | Notes |
| --- | --- | --- | --- | --- |
| 1 | Instrumentation, covering everything in ADR-0010 step 1 | **BACKEND** (shared transmit path, client, streamer sizes), with QQQ LIVE and XSP adding the decision time in their runners | – | **Started 2026-12-08.** Read-only logging plus stored timestamps. No price changes. |
| 2 | QQQ fast order-status polling | **QQQ LIVE** | #67 (merged) | Endorsed. A replay shows identical decisions, and request counts stay within budget. |
| 3 | XSP faster executor polling (no faster than about 0.25 s, within the request budget) and broker-stop readback every 1–2 s, or near the trigger | **XSP session** | 1 | Entry polling: in #84, at 0.5 s. **Broker-stop readback: open**, as a follow-up after #84. |
| 4 | Quote priming (XSP part: in #84): at 09:44, XSP spot (a fresh tick required: on 12-08 the spot carried the previous day's value) plus 0DTE strikes K±2 and the wings, about 20 symbols. QQQ band at 10:29, with a bounded candle wait. | **XSP session** and **QQQ LIVE** | 1 | A priming failure falls back to today's path and never delays an action. Priming never makes a stale quote count as fresh. |
| 4b | Explicit `position_intent="open"` on opening combos skips the per-submit ledger scan; closes, unwinds and the kill switch keep it | **BACKEND** (own PR); then the XSP entry passes it | – | Changes behaviour. Either verify on paper that Alpaca refuses a `*_to_open` on an opposite position, or keep one `GET /v2/positions` guard that falls back to the full ledger check when the account holds any combo symbol. Tests: an explicit-open entry makes no `/v2/orders?status=all` request; a close without the intent still reads the ledger; the kill switch and the unwind never pass it. Land it with or before XSP's pricing PR. |
| 5 | Persistent Alpaca client | **BACKEND** | 1 | ADR-0010 condition 3, including the test hook. |
| 6 | Mid-price repricing per the user's 2026-12-08 decision: the XSP entry with a $0.10 maximum concession; the QQQ entry and close, with the close capped at $1.00 | **XSP session** (iron_fly) and **QQQ LIVE** (qqq_credit_spread) | 1, plus a replay against stored quotes | One PR per strategy. Each states its exact rule (the quick-miss cadence, and what the $0.10 is measured against) and its replay results. Keep the X3 capped backstop. |
| 7 | `trade_updates` listener | BACKEND, with XSP consuming it | 1–6 and a measured gap | Only if needed. **Its first use case: an event for a resting XSP broker stop wakes an immediate REST readback of that order, and the fill is booked from that readback, never from the payload.** This is detection only; the fill is already fast. Also confirming XSP cancels (X2). It's a wakeup only, per ADR-0010 condition 2. |
| 8 | Ledger read reuse | BACKEND | 1 and a measured cost | Only if needed. |
| – | Tests | **QA** | each task | Covers the observer, the paper lock, cancel/fill races, partial fills, 429s and uncertain writes. Mutation-checks each guard. Adds latency metrics to the catalog. |
| – | Before/after measurement | **TRADING MONITOR** | 1 deployed | Reports p50, p90 and max action fill time per order type, with depth shortfalls, after each deploy. Read-only. |

Every runtime PR goes through CODE REVIEWER at its exact head, then QA CI, then
VERSION CONTROL with the user's OK. Each is deployed with a SYSTEM MAINTAINENCE restart
outside 09:30–17:05 ET. No live interaction in 09:45–09:50 ET.

## 4. Acceptance

- **Per order type:** action fill time p90 ≤ 1.0 s over the first 20 actions after the
  relevant tasks are deployed. TRADING MONITOR reports it from task 1's data.
- **Days excluded and reported separately:** days without two-sided quotes, and days
  where the size at the touch was smaller than the order.
- **If the goal is missed after tasks 1–6:** the report says which part of the time was
  depth, pricing, detection or the broker, and the ARCHITECT proposes the next step.
