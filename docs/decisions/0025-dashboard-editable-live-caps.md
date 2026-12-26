# ADR-0025: Live quantity caps editable from the dashboard

> **Changed by [ADR-0029](0029-remove-order-routing-switch.md)** (approved 2026-12-26, not built):
> order routing will no longer be a setting.

Status: **Proposed**. · Date: 2026-12-22.

Source: the user, relayed by the PM: the app goes **live only**, one account, no paper
(ADR-0024 is superseded). The live caps are to be editable from the dashboard, behind the
login and a "real money" confirmation.

This replaces #175's rule "the user raises them by a settings change and a restart". It
needs the login (ADR-0023) first.

## Context

#175 caps each strategy's daily quantity in live mode:

- `strategy_cap(key)` in `broker/account_mode.py` returns `XSP_FLY_MAX_FLIES` /
  `QQQ_SPREAD_MAX_SPREADS` when set. Otherwise it returns 1 in live mode (`DEFAULT_LIVE_CAP`)
  and no cap in paper.
- `capped()` applies `min(sizing, cap)` where the quantity is fixed: the 09:30 fund snapshot
  and the entry sizing. So re-centering, the walk, waits and resends can never exceed it.
- The values come from the process environment only. A change today needs SYSTEM
  MAINTAINENCE and a restart, and restarts are forbidden in market hours.

## Decision (proposed)

### 1. Storage: the cap is in the database, with no ceiling

This is BACKEND's proposal for storage, accepted. The user chose **no ceiling** (2026-12-22,
via the PM).

- **The cap** is a row per strategy in a new table, `strategy_caps`, in the live database
  (`trading-live.db`). The row holds `key`, `cap` and `updated_at`.
  - The database is pinned to the live account (#175's stamp), so a cap can't follow the
    wrong account.
  - The cap and its audit row are written in one transaction (section 4).
  - The app never writes a settings file in live mode.
- **No ceiling.** Any whole number from 0 up is accepted. The quantity is still
  `min(fund sizing, cap)`, so the strategy's allocation of the account's equity still bounds
  it. A large cap can't trade more than the fund sizing allows.
- **The effective cap in live mode:**
  - the saved row when there is one;
  - otherwise `XSP_FLY_MAX_FLIES` / `QQQ_SPREAD_MAX_SPREADS` from the environment, if set;
  - otherwise 1 (`DEFAULT_LIVE_CAP`, as today).

  So the switch still starts at 1 / 1. The environment variables only seed the cap: they
  count until the first save, which writes the row, and are never a ceiling. The app never
  takes `min(environment, row)`.
- **Paper** (kept only as the rollback path) is unchanged: the environment variable, if
  set, otherwise no cap. Paper ignores the table.

### 2. Validation (server side; the UI checks are only a convenience)

The endpoint is `PUT /api/strategies/{key}/cap` with the body
`{cap, expected_cap, confirm_real_money: true}`.

- **Who may call it:** a login session only. The monitor and refresher tokens get 403, as
  ADR-0023 already returns for every non-GET. ADR-0023's Origin check applies.
- **Which strategies:** `{key}` must be `xsp_iron_fly` or `qqq_credit_spread`. Any other
  value returns 404.
- **The cap value:** a whole number, 0 or more (JSON integer; no floats, strings or
  negatives). Anything else returns 422. 0 means the strategy opens nothing on the live
  account.
- **`confirm_real_money` must be `true`** in live mode, so an accidental script or replay
  can't change a real-money cap. Without it the call returns 428.
- **`expected_cap`** must equal the current effective cap. Otherwise the call returns 409
  with the current value, so two open dashboards can't overwrite each other unseen.
- **When it is allowed:** at any time, including after hours and when the trader is an
  observer. Storing a value is harmless; it only acts at the next entry (section 3).

### 3. When a change takes effect: the next entry only, no restart

- `strategy_cap()` reads the effective cap when the cap is applied. The 09:30 fund snapshot
  stores the **uncapped**, funds-based position. The cap is applied when that position is
  read at entry sizing (`fund_sizing()` returns `capped(key, position)`), and the runners
  cap again. The saved row is read from the database (or a cache updated on save), so
  there is **no restart**.
- **The cap is only ever a `min()` over a funds-based size.** With no fund snapshot, the day
  is skipped, never sized from the cap. QQQ's fixed-size branch (`fund_fn` None →
  `max_contracts`, used by tests and replays) must be impossible in live mode: the build
  asserts or refuses it, so a large cap can never size from `max_contracts` instead of
  funds. (CODE REVIEWER, #181.)
- **A position already open, or an entry already sent, is never resized:**
  - this covers its working orders, re-centering, the walk, waits and resends, which keep
    the quantity they started with;
  - lowering a cap, even to 0, never closes or reduces an open position. The position is
    managed to its normal close, and QQQ holds to expiry (ADR-0022). Kill is the only
    thing that flattens.
- **The rule: the cap in force when an entry is sized applies to that entry, raise or
  lower, unless that entry has already started.** This is what the code already does
  (CODE REVIEWER, #181).
  - A change saved before today's entry is sized (XSP about 09:45, QQQ 10:30) applies today.
  - A raise is still bounded by the 09:30 snapshot's funds-based position.
  - A change saved after today's entry has started applies from the next entry, normally
    tomorrow's.

  The PUT response returns `applies: "today's entry" | "next entry"` (BACKEND's values).
  The UI shows "applies to today's entry" or "applies from the next session" (the PM's
  wording, 2026-12-22; the strategies enter once a day, so the two mean the same).

  Rejected: freezing the cap into the 09:30 snapshot. It would add state and a second rule,
  for no safety gain, because the funds-based position already bounds a raise.

### 4. Audit

- **The audit row:** every change writes one row to a new `settings_audit` table, in the same
  transaction as the cap. The row holds:
  - the time;
  - the setting (`cap.xsp_iron_fly`);
  - the old and new value;
  - the fund sizing at the time, for context (the units the allocation allows today);
  - the login session, as a short prefix of its stored hash, never the id;
  - the client IP: the rightmost X-Forwarded-For value, as in ADR-0023.
- **Journal and alert:** each change writes a journal line and sends an alert, for example
  "[LIVE] XSP fly cap 1 → 2 a day". A refused change (422, 409 or 428) is
  logged, but not audited as a change.
- **History:** `GET /api/strategies/{key}/cap/history` returns the last 50 rows. It needs a
  login session; it is not on the monitor list.
- **Retention:** rows are kept forever. There are a few per year.

### 5. The confirmation, raise and lower

- **One rule:** every live change, a raise or a lower, needs the "real money" confirmation.
  The dialog shows the old and new value, and what the fund sizing allows today, for example
  "XSP iron fly: 1 → 2 flies a day, real money (today's allocation sizes 1)". The wording for a lower may be lighter ("This
  reduces size") but it is still a confirmation.
- **Decided (the PM, 2026-12-22):** a lower needs the confirmation too, one rule for both
  directions. The server requires `confirm_real_money: true` for every live change.

### 6. The dashboard

- **The cap field:** each strategy's settings get a cap field showing the effective cap,
  today's fund sizing (read-only, so the user sees when the allocation, not the cap, is the
  limit), and when a change would apply. Save
  opens the confirmation; a 409 reloads the field.
- **Cap history:** a read-only list from `/cap/history`.
- **The no-cap state:** with a cap of 0, the strategy's Activate stays possible, but its
  card says "cap 0: opens nothing".

## What stays the same

- The account mode, the live keys and order routing (`ENABLE_LIVE_ORDERS`) stay
  environment-only.
- The startup check, the database stamp and the masking are unchanged.

## Effort and order

- **BACKEND, ~1–1.5 days:**
  - the two tables;
  - `strategy_cap()` reading the row (else the environment value, else 1);
  - the PUT and history routes, with the validation, the audit and the alert;
  - tests: row, then environment, then 1; `min(fund sizing, cap)`; each refusal, no resize of an open position, "today's entry" versus "next session" around the entry's start, live mode refusing the fixed-size branch,
    and the monitor token's 403.
- **FRONTEND, ~1 day:** the cap field, the confirmation, the history list and the 409
  reload.

**Order:**

1. The login (#179).
2. This PR.
3. The switch to live, on the user's OK. The caps start at 1 / 1.

## The user's answers (2026-12-22, via the PM)

1. **No ceiling:** any whole number from 0 up (section 1).
2. **Lowering a cap needs the confirmation too** (the PM, 2026-12-22).
3. **The chart history is copied into the live database at the switch** (the PM's default; the
   user informed). That is part of the switch checklist, not this ADR.
