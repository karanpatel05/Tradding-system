# ADR-0016: Entries at the fresh natural price (XSP and QQQ)

Status: **Approved, not built.** QQQ LIVE and XSP are building it; this ADR becomes
"Accepted, pending PR #N" once their PRs are open and checked against it, and "Accepted"
once they are on `main`. · Date: 2026-12-10 · Source: the user's decision, relayed by the
PM · Supersedes: the **entry** part of ADR-0010's "Final rule" and ADR-0011's entry
pricing. Closes, stops and emergency exits in those ADRs are unchanged.

## Context

ADR-0010's final rule (2026-12-08) rested both entries at the **exact fresh mid** until
filled or 15:00 ET. A limit at the mid fills only when someone takes it:

- **XSP:** in Alpaca's records, no first try at the mid ever filled. At the signal,
  natural was 0.07–0.12 below the mid on the four x10 days (0.18 on 11-25)
  (`xsp-fill-and-stop-analysis-2026-12-08.md` in the team's shared notes).
- **QQQ:** mid − natural was 0.01–0.03 over 10 sessions, a mean of 0.0205: about $2 a
  spread, or about $107 a day at 52 spreads (`qqq-fill-pricing-2026-12-08.md`).

ADR-0010 kept the immediately fillable prices "on the decision sheet" in case the mid
rule fell short of the sub-second goal. The user had earlier declined them: QQQ's
natural-credit entry, and XSP's natural − 0.05. On 2026-12-10 the user reversed that:
"go with option a, natural price with both strategies", with the floor at the
strategy's minimum credit.

## Decision

### Entry price

- **The limit is the fresh natural credit:**
  - **QQQ:** short bid − long ask;
  - **XSP:** the two short bids − the two long asks, sent as one complete 4-leg iron-fly
    order (ADR-0011's complete-fly rule is unchanged).

  Natural is built from quoted prices, so it is already on the cent: no rounding.
- **Floor at the strategy's minimum credit.** The entry never sends a limit below it.
  - **QQQ:** `qqq_spread_min_credit` (0.02 today).
  - **XSP:** there is no separate minimum-credit setting today; the executor only refuses
    a credit of 0 or less (`alpaca_executor.combo`). XSP's PR states the floor it builds,
    and this ADR records it before it is accepted.
  - **What happens below the floor** (limit = max(natural, floor), resting at the floor;
    or no order until natural is back above it) is stated by each code PR and recorded
    here before acceptance.

### Unchanged from ADR-0010's final rule

- **Rhythm and the resend guard:** read the quotes and the order every 1 s; cancel,
  confirm and resend only when the limit moves by at least 1¢, and for QQQ at most every
  3 s. A 429 backs off and is never an order outcome. One order at a time, remainder only.
- **No PATCH** (ADR-0010 condition 4). ADR-0015 (replace for XSP entry combos) stays
  pending on its own.
- **Quantity and deadline:** the same quantity as sized at the signal, no re-cut, until
  filled or 15:00 ET (half days: the 12:50 close). No skipped day for an unfilled entry.
- **Quote guards on every send:** freshness, `max_leg_spread`, the stub-quote checks.
  `entry_max_drift` stays off.
- **A restart mid-entry** cancels the working order and never re-enters that day.
- **Strikes are fixed at the signal.**

### Not changed by this ADR

- **QQQ close:** the fresh mid from 15:50, capped at $1.00, with the 15:55 takeable last
  resort. Alpaca's 15:45 liquidation stays accepted.
- **XSP stops:** the broker stop-limit at the level − 0.10 (ADR-0006), and the app's
  backstop close at the fresh mid with no cap (ADR-0011).
- **Emergency exits** (kill switch, daily-loss flatten, pre-close flatten) stay
  marketable.
- **XSP's unpaired-leg completion** (legged path: the fresh mid for 5 tries, then the
  takeable price for up to 60 s) is unchanged unless XSP's PR says otherwise.

### Top-of-book size

- **Logging (already built, ADR-0010 task 1):** the Tastytrade streamer records
  `bid_size` and `ask_size` at the touch with every quote. Each order's latency record
  keeps its send-time leg quotes with those sizes, and `GET /api/orders/latency` reports
  `depth_short`: the legs whose displayed size (the bid for a leg sold, the ask for a leg
  bought) was below the order quantity (`backend/app/broker/latency.py`). The code PRs
  keep passing the leg quotes with their sizes on every entry send.
- **Paper fills ignore displayed size.** Alpaca's paper simulator fills a marketable
  order for its full quantity at the touch, whatever size is displayed. On paper a
  natural-price entry should therefore fill at once and in full. That overstates how a
  real account would fill: at 50+ QQQ spreads or 10+ XSP flies, the touch often shows
  less size than the order, and the rest would fill only at a worse price or later. Fill
  speed and fill rate measured on paper are an upper bound, not a forecast for real money.

## Consequences

- **Fills become immediate (on paper).** A limit at the natural is marketable when it is
  sent, so the sub-second goal of ADR-0010 is now reachable for entries; it is still
  measured, not assumed. Resends become rare: one happens only when the touch moves
  before the order fills.
- **Each entry gives up the half-spreads.** Against the mid, the cost is mid − natural:
  - **QQQ:** about 0.02 a spread (about $2), roughly $100 a day at 52 spreads;
  - **XSP:** about 0.07–0.12 a fly ($7–12), roughly $70–120 a day at 10 flies.

  Those figures are from the signal quotes. Against what was actually booked the gap was
  smaller: on the four x10 days before 2026-12-08, XSP's old concession ladder booked about
  0.05 above the natural on average.
- **Max loss.** XSP already sizes its maximum loss from the natural credit at the signal
  (`iron_fly/runner.py`, `max_loss_per_fly(..., nat_c, ...)`), so a fill at the natural
  matches the sizing check. A natural that shrinks before the fill still adds risk beyond
  the sized maximum, as ADR-0010 already accepts (no quantity re-cut). QQQ's maximum loss
  is (width − credit) × qty × 100, so a lower credit raises it by (mid − natural) × qty
  × 100 compared with the mid.
- **QQQ's stand-down check** at the signal compares the **mid** credit with
  `min_credit` (`qqq_credit_spread/runner.py`). Under this rule the order price is the
  natural, so QQQ's PR either moves that check to the natural or records why it stays on
  the mid.
- **Request budget.** The natural moves a full tick whenever one leg's touch moves (the
  mid moves half as much), so the 1¢ guard can fire more often while an order rests. A
  marketable order rarely rests, so overall traffic should fall. The QQQ 3 s minimum and
  the 429 backoff still bound it.
- **ADR-0015 (PATCH for XSP entry resends) matters much less.** With marketable entries,
  resends are rare, so the time a replace would save is small.
- **The backtest matches better.** The XSP full backtest already prices entries at the
  natural (`xsp-fill-and-stop-analysis-2026-12-08.md`).

## Where in the code (planned)

- `backend/app/strategies/qqq_credit_spread/logic.py` and `runner.py`: entry limit from
  the natural credit, floor at `min_credit`;
- `backend/app/strategies/iron_fly/logic.py` (`combo_credits` already returns the
  natural), `runner.py`, `alpaca_executor.py` and `params.py`: entry limit from the
  natural credit, the floor;
- the tests next to each. QQQ LIVE and XSP own these files.
