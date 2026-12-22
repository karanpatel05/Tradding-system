# ADR-0025: Live quantity caps editable from the dashboard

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

### 1. Storage: the database holds the cap, the environment holds the ceiling

This is BACKEND's proposal, accepted.

- **The cap** is a row per strategy in a new table, `strategy_caps`, in the live database
  (`trading-live.db`). The row holds `key`, `cap` and `updated_at`.
  - The database is pinned to the live account (#175's stamp), so a cap can't follow the
    wrong account.
  - The cap and its audit row are written in one transaction (section 4).
  - The app never writes a settings file in live mode.
- **The ceiling** is the existing environment variable for each strategy,
  `XSP_FLY_MAX_FLIES` and `QQQ_SPREAD_MAX_SPREADS`. It is set on the Mac by SYSTEM
  MAINTAINENCE on the user's OK, and is never editable from the UI.
  - This changes the meaning of those variables: they were the cap, and become the most
    the dashboard may set.
  - When unset in live mode, the ceiling is `DEFAULT_LIVE_CEILING`. The user picks that
    value; it is pending, and 5 is proposed.
- **The effective cap** is `min(cap row, ceiling)`. With no row, it is `min(1, ceiling)`,
  which is today's default of 1. A lowered ceiling therefore always wins, even over a higher
  row saved earlier.
- **Paper** (kept only as the rollback path) is unchanged: no row and no variable means no
  cap.

### 2. Validation (server side; the UI checks are only a convenience)

The endpoint is `PUT /api/strategies/{key}/cap` with the body
`{cap, expected_cap, confirm_real_money: true}`.

- **Who may call it:** a login session only. The monitor and refresher tokens get 403, as
  ADR-0023 already returns for every non-GET. ADR-0023's Origin check applies.
- **Which strategies:** `{key}` must be `xsp_iron_fly` or `qqq_credit_spread`. Any other
  value returns 404.
- **The cap value:** a whole number from 0 to the ceiling. Anything else returns 422,
  naming the ceiling ("the most this account allows is 5; raising that is a Mac-side
  change"). 0 means the strategy opens nothing on the live account.
- **`confirm_real_money` must be `true`** in live mode, so an accidental script or replay
  can't change a real-money cap. Without it the call returns 428.
- **`expected_cap`** must equal the current effective cap. Otherwise the call returns 409
  with the current value, so two open dashboards can't overwrite each other unseen.
- **When it is allowed:** at any time, including after hours and when the trader is an
  observer. Storing a value is harmless; it only acts at the next entry (section 3).

### 3. When a change takes effect: the next entry only, no restart

- `strategy_cap()` reads the effective cap at each sizing call: the 09:30 snapshot and the
  entry sizing. The saved row is read from the database (or a cache updated on save), so
  there is **no restart**.
- **A position already open, or an entry already sent, is never resized:**
  - this covers its working orders, re-centering, the walk, waits and resends, which keep
    the quantity they started with;
  - lowering a cap, even to 0, never closes or reduces an open position. The position is
    managed to its normal close, and QQQ holds to expiry (ADR-0022). Kill is the only
    thing that flattens.
- **A change before today's entry applies today:**
  - lowering takes effect, because the entry sizing applies `min` again;
  - raising takes effect only if today's 09:30 snapshot hasn't fixed the quantity yet.
    Otherwise it applies from the next session.

  The UI says which ("applies from today's entry" or "applies from tomorrow").

### 4. Audit

- **The audit row:** every change writes one row to a new `settings_audit` table, in the same
  transaction as the cap. The row holds:
  - the time;
  - the setting (`cap.xsp_iron_fly`);
  - the old and new value;
  - the ceiling at the time;
  - the login session, as a short prefix of its stored hash, never the id;
  - the client IP: the rightmost X-Forwarded-For value, as in ADR-0023.
- **Journal and alert:** each change writes a journal line and sends an alert, for example
  "[LIVE] XSP fly cap 1 → 2 a day (ceiling 5)". A refused change (422, 409 or 428) is
  logged, but not audited as a change.
- **History:** `GET /api/strategies/{key}/cap/history` returns the last 50 rows. It needs a
  login session; it is not on the monitor list.
- **Retention:** rows are kept forever. There are a few per year.

### 5. The confirmation, raise and lower

- **One rule:** every live change, a raise or a lower, needs the "real money" confirmation.
  The dialog shows the old and new value and the ceiling, for example "XSP iron fly: 1 → 2
  flies a day, real money (most allowed: 5)". The wording for a lower may be lighter ("This
  reduces size") but it is still a confirmation.
- **Pending with the user:** whether a lower may skip the confirmation. The proposal is no,
  to keep one rule. If the user says a lower needs none, only the UI changes: the server
  still requires `confirm_real_money: true`, and the UI sends it without asking.

### 6. The dashboard

- **The cap field:** each strategy's settings get a cap field showing the effective cap,
  the ceiling (read-only, marked "set on the Mac") and when a change would apply. Save
  opens the confirmation; a 409 reloads the field.
- **Cap history:** a read-only list from `/cap/history`.
- **The no-cap state:** with a cap of 0, the strategy's Activate stays possible, but its
  card says "cap 0: opens nothing".

## What stays the same

- The account mode, the live keys and order routing (`ENABLE_LIVE_ORDERS`) stay
  environment-only.
- The ceilings stay environment-only.
- The startup check, the database stamp and the masking are unchanged.

## Effort and order

- **BACKEND, ~1–1.5 days:**
  - the two tables;
  - `strategy_cap()` reading the row, clamped to the ceiling;
  - the PUT and history routes, with the validation, the audit and the alert;
  - tests: the clamp, each refusal, no resize of an open position, today versus tomorrow,
    and the monitor token's 403.
- **FRONTEND, ~1 day:** the cap field, the confirmation, the history list and the 409
  reload.

**Order:**

1. The login (#179).
2. This PR.
3. The switch to live, on the user's OK. At the switch, SYSTEM MAINTAINENCE sets the
   ceilings if the user wants other than the default.

## Open for the user (via the PM)

1. **The ceiling:** `DEFAULT_LIVE_CEILING` (proposed 5 a day per strategy), or a value per
   strategy.
2. **Lowering a cap:** whether a lower needs the confirmation (proposed yes).
