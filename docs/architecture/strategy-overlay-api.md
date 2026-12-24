# `GET /api/chart/strategy-overlay`: the contract (DRAFT)

The chart's strategy overlay shows today's P&L for the strategy that trades the charted symbol. It also draws that strategy's strike lines and entry time.

BACKEND publishes this contract early so FRONTEND, QQQ LIVE and XSP can build against it. If ARCHITECT's ADR changes anything, this file changes in the same PR and the change is announced.

## Request

`GET /api/chart/strategy-overlay?symbol=QQQ`

- Login only. It is not on the monitor-token allow-list.
- `symbol` is normalized like the chart's own symbols (upper case, `chart_data.normalize_symbol`); a bad symbol gets 400.
- There is a fixed mapping, decided by the user, and nothing else gets an overlay:

  | symbol | strategy |
  |---|---|
  | `QQQ` | `qqq_credit_spread` |
  | `XSP` | `xsp_iron_fly` |

  Any other valid symbol (SPX, SPY, …) gets `200` with `"status": "none"`, `"strategy": null`, and nothing else filled in. It is never a 404, so the chart needs no special case.
- The response is cached for 5 s, shared across clients, per symbol.

## Response

```json
{
  "symbol": "QQQ",
  "strategy": "qqq_credit_spread",
  "session_date": "2026-12-28",
  "status": "open",
  "pnl": {
    "open": -42.0,
    "realized": 0.0,
    "total": -42.0,
    "approximate": false,
    "approximate_reason": null,
    "as_of": "2026-12-28T11:02:05-05:00"
  },
  "entry_time": "2026-12-28T10:30:04-05:00",
  "lines": [
    {"kind": "short_strike", "price": 520.0, "label": "Short 520 P", "symbol": "QQQ261228P00520000"},
    {"kind": "long_strike",  "price": 518.0, "label": "Long 518 P",  "symbol": "QQQ261228P00518000"}
  ],
  "series": [
    {"t": "2026-12-28T10:31:00-05:00", "total": -12.0, "approximate": false},
    {"t": "2026-12-28T10:32:00-05:00", "total": -18.0, "approximate": false}
  ]
}
```

### Fields

- `status` is one of:
  - `none`: no overlay for this symbol, or no session for the strategy today;
  - `entering`: an order is working and there are no legs yet;
  - `open`: legs are held;
  - `closed`: flat today, with P&L realized;
  - `expiry_pending`: held to expiry, waiting for the broker's settlement;
  - `unavailable`: the positions read failed (`pnl` is null).
- `pnl` comes from **the same source as the Positions page**, `strategy_positions.live_positions(strat, as_of)`, with no new P&L formula:
  - `open` = `unrealized_pnl`, before closing fees;
  - `realized` = `realized_pnl`, net of fees as booked;
  - `total` = `open + realized`, which matches Positions. It is `null` if either part is `null`; then the chart shows "—", never 0.
  - `approximate` and `approximate_reason` come straight from `live_positions`. A leg valued at its last mark or at $0 makes the total approximate.
  - `as_of` is the moment the positions snapshot was read (ET, ISO with offset).
  - `pnl` is `null` when `status` is `none` or `unavailable`.
- `entry_time` is the strategy session's entry fill time (ET ISO), or `null` before a fill.
- `lines` hold one horizontal line per open option leg, at its strike:
  - `kind` is `short_strike` or `long_strike`;
  - `label` is like `Short 520 P`;
  - `symbol` is the OCC symbol.
  - XSP strikes are on the XSP scale, so they draw on the XSP chart as-is.
  - `lines` is empty when nothing is open. Closed legs draw no line.
- `series` is today's P&L history from `pnl_samples`, one point a minute while the strategy has a session, oldest first:
  - `t` is the minute (ET ISO);
  - `total` is as above and can be `null`;
  - `approximate` is per point.
  - It is empty before the first sample. It doesn't backfill: the sampler only records going forward.
- Half days: nothing special here. Times follow the session's own 13:00 close (ADR-0027).

## `pnl_samples`, which feeds `series`

- One row per (strategy_key, minute): `strategy_key`, `session_date`, `t` (UTC minute), `open_pnl`, `realized_pnl`, `total_pnl`, `approximate`.
- It is written once a minute by a sampler inside the live service. The sampler reads the same `live_positions` snapshot.
- It never places, changes or blocks orders. A failed sample is logged and skipped, never retried into the next minute.
- It samples only while the strategy has a session that day (from `entering` until it is closed or settled), and stops at the session close.

## Compatibility

- These fields are additive. A new field may be added; an existing field is never renamed or retyped without an announcement.

## Open points (filled in from ARCHITECT's ADR)

- Whether to keep `series` while `expiry_pending` after the close.
- How long to keep `pnl_samples` rows.
