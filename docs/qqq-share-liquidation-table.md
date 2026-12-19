# QQQ: booking Alpaca's liquidation of delivered shares (ADR-0022 §8), PR C: the table

This table is built before the code, and each row gets one test labelled with its id.
**Scope:** QQQ LIVE matches and books the sale in `qqq_credit_spread/expiry.py`, reusing
BACKEND's `store.book_share_close(..., "alpaca_liquidation")`. BACKEND's part is the ledger:
`store.expiry_adjustments` subtracts the matched `alpaca_liquidation` fills.

**Today, without C:** a pin day the reconciler books as `shares_open` stays that way. The
banner and the morning alert stay up until someone books it by hand, or until the kill
switch sells and books it (#163). Alpaca's own forced sale is never booked.

## The match (all must hold; otherwise nothing is booked)

- **The order.** A QQQ stock order (`asset_class` us_equity, not `mleg`) that is **not**
  app-tagged and carries Alpaca's marker, `origin == "broker"`. `broker_reason` is recorded
  but not required to be any particular value: no sample of a forced stock liquidation is
  known yet.
- **Side and time.** On the side that **reduces** the lot (a long lot needs sells, a short
  lot needs buys). Submitted after the lot's expiry close, which is the earliest the shares
  can exist. The reconciler's `booked_at` is **not** the bound: Alpaca can liquidate
  before the activities post.
- **Quantity.** The filled quantities sum **exactly** to the open lots, allocated oldest
  first, each lot only from orders after its own expiry close. An order quantity already
  booked against an earlier lot is never used again.
- **Account.** After the fills, the account's QQQ position equals what the app ledger
  expects without the lot(s). That is flat when the app holds nothing else, and it fails
  closed when another tool holds QQQ on the shared account.
- **The orders are final.** If one still works (`new` or `partially_filled`), the match
  waits.

## Rows

| Row | Before | Event | Action | After |
| --- | --- | --- | --- | --- |
| S1 | `shares_open`, lot L | Alpaca's broker-origin orders fill exactly L on the reducing side, after the close; the account is flat | `book_share_close(..., "alpaca_liquidation")`; one info alert | `settled`, realized = the legs + the shares; the ledger (BACKEND) nets the lot to 0; no banner or morning alert |
| S2 | same | the broker fills give this lot **some but fewer** than L shares and every order is final | book nothing; alert once per lot ("Alpaca has liquidated N of the L"); not terminal: re-checked every pass, booked (S1) once the rest is sold. An order that gave this lot nothing (canceled unfilled, or used up by an older lot) is no partial sale | `shares_open` |
| S3 | same | the broker fills come to **more** than L | book nothing; alert once | `shares_open` |
| S4 | same | an **untagged sale without the broker marker** (by hand in the UI, or another tool), even of exactly L | **never booked** (the user's decision); alert once: "sold outside the app; book it by hand" | `shares_open` |
| S5 | same | the broker fills match L, but the account's QQQ position doesn't match the app's expectation (the app's net, less the matched lots and what Alpaca already sold from partial lots, so a partial lot never blocks a whole one) | book nothing; alert once | `shares_open` |
| S6 | same | the order feed or the positions can't be read | book nothing; retry quietly on the next 5-minute pass; alert once if it still fails after 30 minutes | `shares_open` |
| S7 | same | a broker order **before** the lot's expiry close (an earlier day) | ignored | as S1–S6 |
| S8 | same | a broker order is still working (`new` / `partially_filled`) | wait, with no alert | `shares_open`, then S1 or S2 |
| S9 | same | the kill switch already sold and booked L (KH4) | nothing (the row is `settled`) | unchanged |
| S10 | two `shares_open` lots, same side | one broker order covers both | allocated oldest first; each lot books on its own exact match | both `settled` |
| S11 | a long and a short lot at once | – | book nothing; alert once (they offset; as the kill path does) | `shares_open` |
| S12 | `settled` by S1 | the next reconcile pass, or a restart | idempotent: never booked twice; `book_share_close`'s compare-and-set | unchanged |
| S13 | `shares_open` | the kill switch sold part of the lot and Alpaca sold the rest: the kill's tagged fills plus Alpaca's marked fills sum EXACTLY to the lot, every kill order final and priced, no hand sale, the account check (S5, Alpaca's part only: the kill's is already netted) holding | book once (user 12-19): each part at its own price and `source` (`kill_switch` / `alpaca_liquidation`), `share_close.source` "mixed"; the ledger subtracts only Alpaca's part. Alpaca's matcher runs before the kill's (expiry pass, open one-shot, kill endpoint), so no "still open" alert precedes it | `settled` |
| S13b | `shares_open` | kill + Alpaca that don't add up exactly (short, beyond the lot, a hand sale too, or a kill order still working) | book nothing (Alpaca's share is the lot less the kill's; any more is an S3 excess); a working kill order waits; otherwise alert once "closed partly by the kill switch and partly by Alpaca: book by hand" | `shares_open` |
| S14 | `settled` (share close booked in the last 7 days) | a broker sale, or a kill switch sale, that no booking used comes after it, and the account disagrees with the app's ledger: both sold the same shares (a double close) | book nothing; alert once | unchanged |
| S15 | any | the ledger refuses a booked liquidation (more than the lot, or an order that is also the app's): every ledger caller fails closed | alert at once with the cause (not as an unreadable feed) | unchanged |

Alerts are once per lot and kind (their numbers may move); S6 once per outage day. Kill switch and hand sales are allocated to the lots oldest first, like Alpaca's, each quantity given once: a lot a hand sale reached (S4) is alerted with the shares it got, whether or not Alpaca also sold part of it, and is never booked; S15 is checked even when no lot is open, on the day it names.

**Where it runs:** in `reconcile_pending_qqq_expiries` (every 5 minutes, and at startup
recovery), next to `book_kill_share_sales`, and before `alert_open_shares`, so a booked lot
gets no stale morning alert.

**Reads:** one `ledger._page_orders("all", account_symbol="QQQ", after=<the oldest lot's
close>)` and one `account_positions()` per pass, and only while a `shares_open` row
exists. Read-only.
