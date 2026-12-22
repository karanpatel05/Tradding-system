# Go-live readiness plan: Alpaca paper → a real-money Alpaca account (target January 2027)

Status: **draft plan for the user's review; nothing built or changed.** Author: ARCHITECT, at
the user's request relayed by the PM. Each build item below becomes its own PR (and, where it
changes a decision, its own ADR) only after the user approves this plan. Read against `main`
81e3e25. This plan gives engineering readiness only; it is not financial or tax advice.

## 0. Where the app stands today

- **Every write is locked to the paper host** in code: `alpaca_client.trading_base()` raises
  `PaperLockError` unless the base URL is exactly `https://paper-api.alpaca.markets`.
  `orders.py`, the XSP expiry evidence reader (`expiry_evidence.py`) and the status chip
  (`services/alpaca_status.py`) all use the same `is_paper_url` rule. Going live is therefore
  a deliberate code change, not a setting.
- **One key pair and one base URL** (`APCA_API_KEY_ID`, `APCA_API_SECRET_KEY`,
  `APCA_API_BASE_URL` in `backend/.env`), editable from the API tab (ADR-0008).
- **`ENABLE_LIVE_ORDERS`** means "routing on" (ON = tagged orders to paper; OFF = simulated
  fills). The name is misleading once a real account exists.
- **Sizing** is from the 09:30 fund snapshot of account equity (ADR-0004): XSP 1 fly per
  $5,000, QQQ 1 spread per $1,000, with **no per-strategy quantity cap** in live sizing (QQQ's
  `QQQ_SPREAD_MAX_CONTRACTS` only feeds tests and replays). Today's ~$130k paper equity gives
  ~13 flies and ~65 spreads.
- **Daily loss:** XSP halts entries at −$1,000 × flies (`XSP_FLY_MAX_DAILY_LOSS_PER_CONTRACT`);
  QQQ has none (its loss is capped by the spread width). There is no account-wide limit.
- **Access:** the live service listens on the LAN without a login (ADR-0001, the user's
  choice), guarded only by the Host check.
- **Paper behaviour the strategies were tuned on:** marketable orders fill in full at the
  quote whatever the displayed size; a 4-leg XSP combo at the natural can still rest for
  minutes (12-15); Alpaca liquidates near-money expiring QQQ options from about 15:45 when
  the account can't carry assignment.

## 1. The account switch

### 1.1 Separate keys and an explicit account mode (proposed design)

- **`ALPACA_ACCOUNT_MODE` = `paper` (default) | `live`**, read **only from the process
  environment** (the LaunchAgent plist or the compose file), never from `backend/.env` and
  never writable from the API tab. A UI that can be reached on the LAN must not be able to
  switch an account to real money.
- **Two key sets:** `APCA_PAPER_*` and `APCA_LIVE_*`. The app picks the set for the mode; the
  base URL is derived from the mode (`paper-api` or `api.alpaca.markets`), not typed.
- **The paper lock becomes a mode lock:** `trading_base()` allows exactly the host for the
  configured mode, and refuses if the keys and the mode disagree (Alpaca's `/v2/account`
  reports which kind of account the keys belong to; checked at startup and before the first
  write each day).
- **`ENABLE_LIVE_ORDERS` is renamed** (for example `ORDER_ROUTING`) with the old name kept as
  an alias for one release, so "live" means only real money in the app's vocabulary.
- **A visible mode everywhere:** the toolbar, the status chip, every alert and journal line
  carry PAPER or LIVE.

### 1.2 Never mix paper and live data

**Recommended: a fresh database for live**, with the paper database kept read-only as an
archive (and viewable for history). Reasons: the app ledger rebuilds positions from the
**account's** tagged order history, so paper and live ledgers are different by construction;
sessions, fee actuals, fund snapshots and halts are all per account. A `mode` column on every
table would touch every query and risk a paper row leaking into a live decision. The startup
check refuses to trade if the database's recorded mode differs from `ALPACA_ACCOUNT_MODE`.

### 1.3 Guard rails for the first live day

- Two independent conditions to send any live order: `ALPACA_ACCOUNT_MODE=live` in the process
  environment **and** routing on.
- The kill switch is tested against the live account (with no position) before the first
  live session: it must cancel and report `fully_flat` correctly.
- Startup refuses live mode if the trader lock isn't held, or if the account's options
  approval level doesn't allow the strategies' orders (multi-leg, index options).

## 2. Sizing on a smaller real balance (proposed)

- **Per-strategy maximum quantity**, independent of equity: `XSP_FLY_MAX_FLIES` and a live
  `QQQ_SPREAD_MAX_SPREADS` (min(fund sizing, cap)). For the first live weeks: **1 fly and 1
  spread**, raised only by the user.
- **An account-wide daily loss limit** (`MAX_DAILY_LOSS_USD`): once today's realized plus open
  loss across both strategies passes it, entries halt for the day and an alert fires; open
  positions keep their own stops (or, by the user's choice, are flattened).
- **QQQ daily loss:** QQQ has no limit today; with real money, decide whether its width-capped
  loss is enough (question 4.4).
- **Kill-switch check before each session:** a read-only check at 09:30 that the kill
  switch's prerequisites hold (keys valid, routing state known, no stray app orders), with an
  alert if not.
- **Fund snapshot:** unchanged mechanism; the allocation percentages apply to the real
  equity.

## 3. Real execution differs from paper

- **Fills and slippage:** real fills depend on the displayed size and on routing; a 65-spread
  or 13-fly order may fill in part at the touch and the rest worse or later. The app already
  logs top-of-book sizes (`depth_short` for QQQ, the "entry try" lines for XSP).
- **Alpaca's real 0DTE liquidation policy:** paper shows near-money QQQ liquidations from
  about 15:45; the live policy (time, which positions, at market or not, and whether it
  applies to cash-settled XSP) must be confirmed with Alpaca (section 5). ADR-0022 (QQQ holds
  to expiry) relies on it.
- **Real fees:** ADR-0012's estimates were measured on paper's FEE activities (XSP $0.61, QQQ
  $0.04 per contract per fill). The next-day reconciler books Alpaca's real fees either way;
  re-measure the estimates after two live weeks.
- **Re-measure in the first live weeks** (TRADING MONITOR, a weekly note in the shared
  folder):
  - fill time and fill price against the mid and the natural at the signal, per strategy;
  - the XSP entry walk (ADR-0021): how often it fills above the natural, and by how much;
  - QQQ's +1¢ step: the same;
  - XSP broker-stop slippage (trigger to fill) and the app backstop;
  - partial fills and `depth_short` frequency;
  - 429s and request rates per minute;
  - any Alpaca liquidation and its price against the mid.

## 4. Risk items to re-confirm for real money (questions for the user, not changes)

1. **QQQ always holds to expiry (ADR-0022).** With real margin, a pin day could leave the
   account assigned on ~100 × spreads shares. The user expects Alpaca to liquidate. Is that
   still the rule with real money, and at what size?
2. **XSP stops.** The broker stop-limit triggers $0.10 below the 1.5× level and the app's
   backstop closes at the mid with no cap. With real fills, keep both as they are?
3. **Access without a login. DECIDED (2026-12-21): a password login before live**
   (ADR-0023, reversing the tokenless-LAN decision 1285647 / ADR-0001 for live mode). Was: The dashboard can activate strategies and route orders from
   any device on the LAN. With real money, keep tokenless LAN access, or require a login /
   Tailscale-only access (the Docker plan's Caddy, ADR-0020, is one way)?
4. **QQQ without a daily-loss limit.** Is the width-capped loss enough, or add a dollar limit?
5. **The account-wide daily loss limit:** what dollar figure, and on breach, halt entries
   only or also flatten?
6. **Starting size and the scale-up rule:** 1 fly and 1 spread, then what evidence before
   raising it?
7. **Pattern-day-trader rules:** XSP fly entries and stop closes on the same day are day
   trades. If the live account's equity is below the PDT threshold, its day-trade limits
   would block the strategy. Confirm the account type and the current rule with Alpaca.

## 5. Alpaca Elite: questions for Alpaca support

The user asked about Alpaca Elite (as described to the team: a Smart Router, a $30k net deposit
requirement, 1,000 API calls a minute instead of 200, extra order types, possibly with
commissions). These are the questions to send; nothing here assumes the answers.

1. **Options coverage:** does the Elite Smart Router route **options**, including
   **multi-leg (mleg) orders** and **cash-settled index options (XSP)**? Or only equities?
2. **Cost:** the per-contract commission (if any) for options under Elite, and whether the
   regulatory fees change.
3. **API limits:** is the 1,000/min limit per account or per key, and does it cover order
   placement and order-status reads alike? (Our measured use: the shared 200/min has shown
   few 429s since natural-price entries; the XSP walk and resends raise it briefly.)
4. **Order types:** which extra types apply to options (for example, replace on mleg, stop
   orders on index options)?
5. **0DTE handling:** Elite's (and the live account's) expiration-day liquidation policy for
   near-money options, and whether it differs from a standard live account.
6. **Requirements:** the $30k net deposit: is it a minimum balance to keep, and what happens
   below it?

**Recommendation:** decide on Elite after the first live weeks' request-rate and slippage
measurements; the 1,000/min limit only matters if 429s appear at the live size.

## 6. Go-live checklist

Each item is a PR with review, unless marked as an operations step.

1. The account-mode design (1.1, 1.3) as an ADR; then its build: mode lock, two key sets,
   the startup account check, the renamed routing switch, PAPER/LIVE everywhere.
2. The fresh live database and the archived paper database (1.2), with the mode recorded in
   the database.
3. Per-strategy caps and the account-wide daily loss limit (section 2), defaulting to 1 fly /
   1 spread.
4. The user's answers to section 4, recorded as ADRs where they change a rule (access,
   loss limits, QQQ hold-to-expiry under real margin).
5. Alpaca's answers to section 5 and the live 0DTE liquidation policy, recorded in the
   shared notes.
6. **Operations:** the live account funded and approved for options (spreads, index
   options); live keys created by the user and placed in the process environment by the
   user (never pasted into chat or the API tab).
7. **Dry run (operations):** start in live mode with **routing off** after hours: the ledger
   reads the live account, recovery is clean, the kill switch reports `fully_flat`, the
   status chip shows LIVE, the fund snapshot reads the real equity.
8. **First live session (the user's explicit go):** 1 fly and 1 spread, with TRADING MONITOR
   watching both entries and closes and SYSTEM MAINTAINENCE on hand.
9. Daily review for the first two weeks (section 3), then a scale-up decision by the user.

## 7. Rollback to paper

- **Instant stop:** the kill switch (flatten) or Pause, then routing off.
- **Back to paper:** after hours and flat, set `ALPACA_ACCOUNT_MODE=paper`, point the service
  at the paper database, restart (SYSTEM MAINTAINENCE). The live database stays as an
  archive. No code change, because both modes ship together.
- **What can't be rolled back:** real fills and fees already incurred; an open live position
  must be closed (kill switch or by hand) before switching.

## 8. Suggested timeline (from 2026-12-16)

| When | What |
| --- | --- |
| Week of 12-21 | The user answers section 4; questions to Alpaca support sent (section 5); the account-mode ADR drafted. |
| 12-28 to 01-08 | Build and review: account mode, fresh live DB, caps and the account-wide limit. Paper keeps trading throughout. |
| By 01-08 | Live account funded and approved; live keys installed by the user; dry run with routing off. |
| Mid-January | First live session at 1 fly / 1 spread, on the user's go. |
| Two weeks after | Review of live fills, slippage, fees and 429s; the user decides on scaling and on Elite. |

The Docker plan (ADR-0020) is independent; doing both at once is not recommended. Go live on
the current LaunchAgent setup first, or move to Docker first and go live after, at the user's
choice.
