# `GET /api/chart/strategy-overlay`: implementation notes

**The contract is ADR-0028 §4** (docs/decisions/0028-chart-strategy-pnl.md, PR #220). This file only records how the backend implements it and the hooks the strategies fill in. It replaces BACKEND's earlier draft (268efef), which used a different shape.

## What is live in this PR (the stub)

- The route is registered: login only. The monitor token is refused with 403, and a request without a login gets 401.
- It uses a 5 s cache per symbol, shared by every pane, with one read per symbol per window.
- A symbol no strategy overlays (SPX, AAPL, …) returns `{"symbol": "...", "strategies": []}`.
- For QQQ and XSP it returns the full ADR shape: `key`, `name`, `state`, `day`, `entry_time`, `close_time`, `pnl`, `lines` and `series`. Times are UTC ISO with `Z`.
- `pnl` comes only from `strategy_positions.live_positions(strat, as_of)`, read at the same `as_of` as the response:
  - `open` = `unrealized_pnl` (gross);
  - `realized` = `realized_pnl` (net of fees);
  - `total` = `open + realized`, or `null` with a `reason` when either part is unknown;
  - `approximate` and `reason` are copied from `live_positions`.
- `series` is `[]` until the `pnl_samples` sampler lands, later in this PR.

## The strategy hooks (`strategies/base.py`)

| Hook | Default | Who fills it in |
|---|---|---|
| `chart_symbols: tuple[str, ...]` | `()` | Set in this PR: QQQ is `("QQQ",)`, XSP is `("XSP",)` |
| `async chart_session(today) -> dict \| None` | Built from `session_today`. No session, or `waiting`/`skipped`/`missed`, means no position. `expiry_pending` is `expiring`. `closed`/`settled`/`error` are `settled`. Anything else is `open`. `entry_time` is the session's `entry_time` key when present. | QQQ LIVE and XSP override it with their own states, including QQQ's expiring window up to the 16:04 classification (13:04 on a half day). |
| `async chart_overlay(session) -> list[{price, kind, label}]` | `[]` | QQQ LIVE: short, long and breakeven. XSP: body, wings and breakevens. |

The dict `chart_session` returns must carry `state` (`open`, `expiring` or `settled`) and `entry_time` (an aware datetime or `None`). The whole dict is passed to `chart_overlay`, so a strategy can put its strikes and credit in it.
