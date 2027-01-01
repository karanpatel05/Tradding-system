# Architecture decision records

Short records of decisions that shape the system. Each says what was decided, why, what
it costs, and where it lives in the code. The ARCHITECT keeps these current. A new
cross-cutting decision gets a new ADR in the same PR that implements it. To change a
decision, write a new ADR that supersedes the old one; don't edit the old one.

Status values:

- **Proposed**: designed, waiting for the user's OK.
- **Approved, not built**: the user approved the design; the build is not on `main` yet.
- **Accepted**: on `main`.
- **Accepted, pending PR #N**: approved by the user and implemented in an open PR, not yet on `main`.
- **Superseded by ADR-NNNN**.

| ADR | Decision | Status |
| --- | --- | --- |
| [0001](0001-tokenless-lan-host-allowlist.md) | Tokenless LAN access, protected by a Host allowlist | Accepted (1285647, #21) |
| [0002](0002-safe-mode-removed.md) | App-wide SAFE_MODE removed | Accepted (c1d121a) |
| [0003](0003-xsp-replaces-spy.md) | XSP (cash-settled) replaces SPY as the live iron fly | Accepted (#36) |
| [0004](0004-fund-allocation-0930-snapshot.md) | Size live strategies from a 09:30 ET fund snapshot | Accepted (#35) |
| [0005](0005-single-trader-lock.md) | Only one backend per database may trade | Accepted (#42) |
| [0006](0006-broker-stop-limits.md) | Broker-side stop-limits for iron fly shorts | Accepted (XSP #43; SPY #30 removed by ADR-0013) |
| [0007](0007-no-direct-pushes-to-main.md) | Changes reach `main` only by PR | Accepted (team convention) |
| [0008](0008-only-live-service-writes-settings-and-db.md) | Only the live service writes the real `.env` and `trading.db` | Accepted (phases 1 and 2a: #61, #62); phase 2b approved, not built |
| [0009](0009-tastytrade-session-isolation.md) | Tastytrade session isolation (the store file is unused; remove it; future persistence per process) | Accepted (#61, #62, #58) |
| [0010](0010-sub-second-fills.md) | Sub-second fills for XSP and QQQ (infrastructure first; final rule: the QQQ close at the mid; entry pricing superseded by ADR-0016) | Accepted (#95, #103; infrastructure #77, #81, #111, #112) |
| [0011](0011-xsp-stop-close-at-mid.md) | XSP stop close at the fresh mid, no cap; complete-iron-fly entries; broker stop-limit unchanged (amends ADR-0006) | Accepted (#103) |
| [0012](0012-book-real-alpaca-fees.md) | Book Alpaca's real fees, reconciled the next day (better same-day estimates) | Accepted (#98, #99, #100, #104) |
| [0013](0013-remove-spy-strategy.md) | Remove the archived SPY iron fly from the app (data kept; legacy ledger retirement stays) | Accepted (#105, #106, #108, #116, #119, #117) |
| [0014](0014-trade-updates-stream.md) | Alpaca trade_updates stream for order state (wakeups; polling fallback) | Accepted; steps 1–2 live (#112, #113; shadow on since 2026-12-09) |
| 0015 (not written) | Replace (PATCH) for XSP entry combo resends | Parked: not pursued (the user, 2026-12-10); revisit only if natural entries still need many resends |
| [0016](0016-natural-price-entries.md) | XSP and QQQ entries at the fresh natural price, floored at the signal's natural credit (supersedes the entry part of ADR-0010/0011) | Accepted (#124, #126; live since 2026-12-10); floor superseded by ADR-0017 (XSP #136, QQQ #141) |
| [0017](0017-natural-entries-no-floor.md) | Natural-price entries without a signal floor; the stub check and bad signal data hold and never skip (supersedes ADR-0016's floor and signal skips) | Accepted (XSP #136, #139; QQQ #141; live since 2026-12-15) |
| [0018](0018-xsp-trades-half-days.md) | XSP trades half days: late-start guard 60 min, entry cutoff min(15:00, close − 30) | Accepted (#137; live since 2026-12-15) |
| [0019](0019-xsp-recenter-unfilled-entry.md) | Re-center an unfilled XSP fly on the live spot (1.0 pt, 3 s, 30 s cooldown; quantity fixed) | Accepted (#138; live since 2026-12-15) |
| [0021](0021-entry-price-improvement-walk.md) | A short price-improvement step before the natural: XSP 15 s walk from natural + ½ gap; QQQ natural + 1¢ for 3 s (amends ADR-0017) | Accepted (#149, #150; live since 2026-12-15) |
| [0022](0022-qqq-always-hold-to-expiry.md) | QQQ always holds the spread to expiry: no 15:50 close; every day classified at 16:04 (OTM, ITM, pin); setting to revert | Approved, not built (QQQ LIVE after #154; BACKEND the backtest) |
| [0023](0023-password-login-for-live.md) | A password login, required in live mode (amends ADR-0001's tokenless LAN for live) | Approved, not built (token files and the monitor list amended 2026-12-22) |
| 0024 | Several trading accounts together (draft #178) | Superseded: the user goes live only |
| [0025](0025-dashboard-editable-live-caps.md) | Live quantity caps editable from the dashboard (database cap, no ceiling, audit) | Proposed |
| [0027](0027-trade-every-trading-day.md) | Trade every trading day, half days included, live and in backtests (one shared XNYS calendar) | Approved, not built |
| [0028](0028-chart-strategy-pnl.md) | Strategy P&L on the Chart (QQQ and XSP windows; same P&L as Positions) | Approved, not built |
| [0029](0029-remove-order-routing-switch.md) | Remove the order-routing switch; only the armed live service may send orders | Approved; A1, A2, B and C built, D follows |
| [0030](0030-released-version.md) | The live service runs the released version; only an approved restart changes it | Approved, not built |
| 0031 (not merged, #265) | IBKR as a second broker | Stopped by the user, 2026-12-26 |
| [0032](0032-qqq-range-edge.md) | QQQ range-edge: a second QQQ spread that never shares a contract with today's; off by default | Approved to build, switched off; not built |

Template:

```
# ADR-NNNN: <decision>
Status: ... · Date: YYYY-MM-DD · Source: <PR / commit>
## Context
## Decision
## Consequences
## Where in the code
```
