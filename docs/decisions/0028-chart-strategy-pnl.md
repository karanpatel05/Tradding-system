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
- **Declared per strategy:** each strategy declares `chart_symbols`, a list of the symbols
  it overlays (`["QQQ"]` and `["XSP"]`). A new strategy adds its own symbols, with no
  change to the chart code.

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
- **Delivered shares:** QQQ with shares delivered (`shares_open`) is `open`, because a
  position is held and its P&L moves with price. It draws no option lines.
- **A banner field:** `banner: "pin" | "shares" | null` links to the existing banner. It
  is "pin" when `held_to_expiry.kind` is "pin", and "shares" for `shares_open`.
- **The states:**

  | State | QQQ (holds to expiry, ADR-0022) | XSP |
  | --- | --- | --- |
  | `open` | Live from the marks, until the session close (16:00, or 13:00 on a half day, ADR-0027) | Live from the marks |
  | `expiring` | From the close until the day is **booked**, including overnight after the 16:04 classification until the next morning's booking (ADR-0022). The P&L is the value `live_positions` returns, labelled provisional by the UI. A day in `error` that still holds past the bell is also `expiring` | From the close until the cash settlement is booked |
  | `settled` | Booked: an Alpaca liquidation, a hold-off close or the morning expiry booking | Stops booked, and the rest at the cash close |
  | `no_position` | No position today (no session, or none entered) | No position today (no session, or none entered; the usual case while XSP's cap is 0) |

### 3. P&L over time

- **What's stored:** the live service samples each strategy's total once a minute while
  the strategy has a session that day, and stores it in a new table, `pnl_samples`:
  `strategy_key`, `t`, `open`, `realized`, `total`, `approximate`.
- **No extra data calls:** each sample reuses the marks `live_positions` reads.
- **Who writes it:** only the live service (ADR-0008). If a sample fails, the failure is
  only logged; it never affects trading.
- **When it samples:** from entry until the **session close**. It doesn't sample during
  `expiring`, because there are no fresh marks after the close.
- **What `series` returns:** today's samples, in every state, including `expiring` and
  `settled`, so the day's line stays on the chart.
- **Retention:** rows are kept for 365 days and pruned once a day after the close by the
  sampler. The chart shows only today; older rows are for checking.
- **History** starts on launch day. Earlier days aren't backfilled.

### 4. The API contract

`GET /api/chart/strategy-overlay?symbol=<SYMBOL>`

- **Who may call it:** a login session only. It isn't on the monitor token's list.
- **What it costs:** read-only, with a 5 s server-side cache shared by every pane and
  tab. The UI polls every 5 s while the Chart is visible, and stops when it's hidden.
- **The response:** for a symbol no strategy overlays (SPX, AAPL, …),
  `{"symbol": "...", "strategies": []}`. Otherwise:

```json
{
  "symbol": "QQQ",
  "as_of": "2026-12-28T15:31:05Z",
  "strategies": [
    {
      "key": "qqq_credit_spread",
      "name": "QQQ first-hour credit spread",
      "state": "open",
      "day": "2026-12-28",
      "entry_time": "2026-12-28T15:30:12Z",
      "close_time": "2026-12-28T21:00:00Z",
      "pnl": {"open": 12.5, "realized": -0.32, "total": 12.18,
              "approximate": false, "provisional": false, "reason": null},
      "banner": null,
      "lines": [
        {"price": 520.0, "kind": "short",     "label": "Short 520 P"},
        {"price": 519.0, "kind": "long",      "label": "Long 519 P"},
        {"price": 519.62, "kind": "breakeven", "label": "Breakeven 519.62"}
      ],
      "series": [{"t": "2026-12-28T15:31:00Z", "total": 4.0}]
    }
  ]
}
```

Field rules:

- **Times** are UTC ISO strings, so the UI converts them.
- **`state`** is one of `open`, `expiring`, `settled` or `no_position`.
  - With `no_position`, `pnl`, `lines`, `series` and `entry_time` are `null` or empty.
- **`pnl.*`** values are dollars, rounded to cents.
  - `total` is `null` when any part of it is unknown, and `reason` says why.
- **`lines`** come from the strategy itself: each strategy implements
  `chart_overlay(session) -> list[line]`. The `kind` is `short`, `long`, `body`, `wing` or
  `breakeven`.
  - QQQ: the short and long strikes, and breakeven = short strike ∓ the net credit per
    share (put spread: short − credit; call spread: short + credit).
  - XSP: the body, both wings, and two breakevens = body ± the net credit.
- **`series`** holds today's `pnl_samples`, oldest first, at most one point a minute.
- **`pnl.provisional`** is carried from `live_positions` as-is; after the close it can be
  false (for example `expiry_unconfirmed`). The UI labels every `expiring` figure
  provisional, whatever the flag.
- **`banner`** is `"pin"`, `"shares"` or `null` (section 2).
- **The hooks** on `BaseStrategy`:
  - `chart_symbols`;
  - `chart_session(today)`, a default state mapping each strategy overrides;
  - `chart_overlay(session)`, which returns the lines.

  QQQ LIVE and XSP implement `chart_session` and `chart_overlay`.

### 5. The UI (FRONTEND)

- **The price pane:** dashed strike and breakeven lines, and an entry-time marker.
- **The pane header:** a P&L badge. It shows the total; hovering shows the realized and
  open parts; "≈" marks an approximate value.
- **Under the candles:** a thin P&L sub-pane with today's `series` line and a zero line.
- **States:** `no_position` ("XSP iron fly: no position today"), `expiring` (labelled
  "provisional") and `settled`, plus a `null` total shown as "—" with its reason.
- **The banner:** a red badge, linking to the existing pin or shares banner, when
  `banner` isn't null.

### 6. Live safety

- The feature is read-only: no new order path and no new broker call.
- Marks and quotes come from the existing market-data streamer (Tastytrade DXLink). The
  only addition is the XSP and SPX index subscriptions.
- A failure in the endpoint or the sampler never reaches a trading path.

## Build (in parallel once the contract is fixed)

| Who | What | Effort |
| --- | --- | --- |
| BACKEND | Check after hours, once, whether DXLink serves SPX and XSP candles; if not, build 1-minute bars from the index quotes into the archive from launch. Add XSP and SPX to `chart_data` and the archive. Build the endpoint over `live_positions`, the `chart_symbols` registry, `pnl_samples` and the sampler, the 5 s cache, and tests | ~2 days |
| QQQ LIVE | `chart_overlay` for the spread (strikes, breakeven) and its `open` / `expiring` / `settled` mapping | ~0.5 day |
| XSP | `chart_overlay` for the fly (body, wings, breakevens) and its states | ~0.5 day |
| FRONTEND | QQQ and XSP as default panes, SPX in symbol search, and the lines, badge, P&L sub-pane and states, built against the contract with mocked responses until BACKEND lands | ~2–2.5 days |

CODE REVIEWER reviews each PR. Merges go through VERSION CONTROL on the user's OK.
Restarts go through SYSTEM MAINTAINENCE, never from 09:30 to 16:00 ET.

## Tests

- **Parity:** the endpoint's `pnl` equals `live_positions` for the same `as_of`. Each
  part, realized and open, is compared separately.
- **The states:** each state is exercised for both strategies, including QQQ's expiring
  window on a half day.
- **Symbols with no overlay:** SPX and any unmapped symbol return an empty list.
- **Unknown values:** `null` P&L when a short leg has no mark; `approximate` when a leg
  uses its last mark.
- **The sampler:** at most one sample a minute; a failure is logged and never raised; no
  sample on a `no_position` day.
- **Access:** without a login the endpoint answers 401, and with the monitor token 403.
