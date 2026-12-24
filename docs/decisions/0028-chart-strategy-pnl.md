# ADR-0028: Strategy P&L on the Chart (QQQ and XSP windows)

Status: **Approved** by the user (2026-12-24, via the PM); not built.

The user asked: "add XSP, SPX on chart and CHART section should show pnl eg. if QQQ is
trading Spread and under qqq ticker window it should show PNL as per price movement and
same for other strategies too."

## Decision

### 1. Windows and mapping

- **Default panes:** QQQ and XSP. SPX is available in symbol search only.
- **Where each strategy shows:**
  - QQQ: the `qqq_credit_spread` overlay.
  - XSP: the `xsp_iron_fly` overlay.
  - SPX: a plain chart, with **no** overlay and no ×10 mapping (the user's answer).
- **A fixed mapping**, decided by the user: `QQQ → qqq_credit_spread` and
  `XSP → xsp_iron_fly`. Any other symbol gets `status: "none"`. A new strategy adds a row
  to the mapping.

### 2. One P&L, the same as Positions

- **Reuse the existing calculation.** The chart's figures come from
  `services/strategy_positions.live_positions(strat, as_of)`, the same function the
  Positions screen and the strategy cards use. The chart never computes P&L with its own
  formula.
- **Today's total = realized + open:**
  - realized is net of fees, as in the Journal;
  - open is gross, before the fees to close.
- The label says so: "realized (after fees) + open (before closing fees)".
- **Approximate and unknown values:**
  - `approximate` is true when a leg is valued at its last mark this session;
  - P&L is `null`, shown as "—" with the reason, when a short leg near the money has no
    mark.
- **The states** (`status`, as in the contract):
  - `none`: no overlay for this symbol, or no session for the strategy today. The usual
    XSP case while its cap is 0.
  - `entering`: an entry order is working and there are no legs yet.
  - `open`: legs are held, with P&L live from the marks until the session close (16:00,
    or 13:00 on a half day, ADR-0027).
  - `expiry_pending`: held through the close, until the day is **booked**. For QQQ that
    includes overnight after the 16:04 classification, until the next morning's booking
    (ADR-0022). The P&L is the provisional value `live_positions` returns, labelled
    "provisional".
  - QQQ with delivered shares (`shares_open`) maps to `open`: a position is held and its
    P&L moves with price. It draws no option lines.
  - A field `banner: "pin" | "shares" | null` links to the existing banner. It is "pin"
    when `held_to_expiry.kind` is "pin", and "shares" for `shares_open`.
  - `closed`: flat today with P&L booked (stops, the cash settlement, or the QQQ expiry
    booking).
  - `unavailable`: the positions read failed, and `pnl` is null.

### 3. P&L over time

- **What's stored:** the live service samples each strategy's total once a minute while
  the strategy has a session that day, and stores it in a new table, `pnl_samples`:
  `strategy_key`, `t`, `open`, `realized`, `total`, `approximate`.
- **No extra data calls:** each sample reuses the marks `live_positions` reads.
- **Who writes it:** only the live service (ADR-0008). If a sample fails, the failure is
  only logged; it never affects trading.
- **When it samples:** from `entering` until the **session close**. It doesn't sample
  during `expiry_pending`, because there are no fresh marks after the close.
- **What `series` returns:** today's samples, in every status, including
  `expiry_pending` and `closed`. The day's line stays on the chart after the close, and
  the badge shows the provisional, then the booked, total.
- **Retention:** rows are kept for 365 days and pruned once a day after the close by the
  same sampler. That is about 390 rows per strategy per day. The chart shows only today;
  older rows are for checking.
- **History** starts on launch day. Earlier days aren't backfilled.

### 4. The API contract

**The single source of truth is `docs/architecture/strategy-overlay-api.md`**, BACKEND's
#221. That file holds the exact response shape. This ADR fixes these rules for it:

- **Request:** `GET /api/chart/strategy-overlay?symbol=<SYMBOL>`.
  - A login session only; it isn't on the monitor token's list.
  - A bad symbol gets 400.
  - The response is cached for 5 s, shared across clients, per symbol.
- **The response:** one object per symbol, with `symbol`, `strategy`, `name`,
  `session_date`, `status`, `pnl`, `entry_time`, `close_time`, `lines` and `series`.
- **Times:** ET ISO strings with the offset.
- **`pnl`:** `{open, realized, total, approximate, approximate_reason, as_of}`, taken
  straight from `live_positions`.
  - `total` is `null` when either part is null; `approximate_reason` then says why.
  - `pnl` is `null` for `none` and `unavailable`.
- **`close_time`:** the session close, from the shared calendar (ADR-0027).
- **`lines`:**
  - One line per open option leg at its strike: `kind` is `short_strike` or
    `long_strike`, with `label` and the OCC `symbol`. On the XSP fly, the two shorts at
    the body draw as two `short_strike` lines at the same price, and the wings draw as
    `long_strike` lines.
  - Plus `breakeven` lines (`symbol` null) from a per-strategy hook,
    `chart_breakevens(session) -> list[float]`:
    - QQQ: the short strike ∓ the net credit per share (put spread: short − credit; call
      spread: short + credit);
    - XSP: the body ± the net credit.
  - `lines` is empty when nothing is open.
- **`series`:** `[{t, total, approximate}]`, from `pnl_samples`, oldest first.

### 5. The UI (FRONTEND)

- **The price pane:** dashed strike and breakeven lines, and an entry-time marker.
- **The pane header:** a P&L badge. It shows the total; hovering shows the realized and
  open parts; "≈" marks an approximate value.
- **Under the candles:** a thin P&L sub-pane with today's `series` line and a zero line.
- **States:**
  - `none`: "XSP iron fly: no position today", or nothing at all for an unmapped symbol;
  - `entering`;
  - `expiry_pending`;
  - `closed`;
  - `unavailable`;
  - a `null` total shown as "—" with its reason.

### 6. Live safety

- The feature is read-only: no new order path and no new broker call.
- Marks and quotes come from the existing market-data streamer (Tastytrade DXLink). The
  only addition is the XSP and SPX index subscriptions.
- A failure in the endpoint or the sampler never reaches a trading path.

## Build (in parallel once the contract is fixed)

| Who | What | Effort |
| --- | --- | --- |
| BACKEND | Check after hours, once, whether DXLink serves SPX and XSP candles; if not, build 1-minute bars from the index quotes into the archive from launch. Add XSP and SPX to `chart_data` and the archive. Build the endpoint over `live_positions`, the fixed symbol mapping, the leg lines, `pnl_samples` with the sampler and the 365-day pruning, the 5 s cache, and tests | ~2 days |
| QQQ LIVE | `chart_breakevens` for the spread, and its `status` mapping (`entering`, `open`, `expiry_pending`, `closed`) | ~0.5 day |
| XSP | `chart_breakevens` for the fly, and its `status` mapping | ~0.5 day |
| FRONTEND | QQQ and XSP as default panes, SPX in symbol search, and the lines, badge, P&L sub-pane and states, built against the contract with mocked responses until BACKEND lands | ~2–2.5 days |

CODE REVIEWER reviews each PR. Merges go through VERSION CONTROL on the user's OK.
Restarts go through SYSTEM MAINTAINENCE, never from 09:30 to 16:00 ET.

## Tests

- **Parity:** the endpoint's `pnl` equals `live_positions` for the same `as_of`. Each
  part, realized and open, is compared separately.
- **The states:** each status is exercised for both strategies, including QQQ's
  `expiry_pending` window on a half day.
- **Symbols with no overlay:** SPX and any unmapped symbol return `status: "none"`, with
  the rest empty.
- **Unknown values:** `null` P&L when a short leg has no mark; `approximate` when a leg
  uses its last mark.
- **The sampler:** at most one sample a minute; a failure is logged and never raised; no
  sample on a `none` day or after the session close; `series` is still returned during
  `expiry_pending` and `closed`; rows older than 365 days are pruned.
- **Access:** without a login the endpoint answers 401, and with the monitor token 403.
