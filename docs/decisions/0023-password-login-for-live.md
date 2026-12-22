# ADR-0023: A password login, required in live (real-money) mode

Status: **Approved, not built** (BACKEND builds the session auth, FRONTEND the login screen).
· Date: 2026-12-21 · Source: the user's choice, relayed by the PM: "add a password login
before live" · Amends: **ADR-0001** (tokenless LAN access): for live mode this reverses the
tokenless decision of commit 1285647; paper mode may stay tokenless.

## Context

ADR-0001 removed the app token (1285647, the user's deliberate choice) and kept only a Host
allowlist. Anyone who can reach the dashboard on the LAN or over Tailscale can therefore
press Kill, change order routing or settings, or activate a strategy. With the switch to a
real-money Alpaca account (the go-live spec, `architect-live-mode-build-spec.md`; #156), the
user chose a password login first.

## Decision

- **App-level session auth.** The user sets the password with a no-echo CLI; only a slow
  hash (argon2id or scrypt) is stored. No session ever sees the password.
- **Live mode requires it.** With `ALPACA_ACCOUNT_MODE=live` and no password set, the trader
  refuses to start (a startup check: observer, "live mode requires a password", one
  alert). **Paper mode warns only** (a dismissible "no password set" banner), keeping
  ADR-0001's tokenless access for paper. Once a password is set, it is enforced in both
  modes.
- **What it protects:** every route and the WebSocket, including Kill, routing, settings and
  activation. Only `GET /health` stays open, and it returns **nothing sensitive**: only
  `status`, and the booleans `trader` and `settings_writable`. The account mode, the reason
  text, the version and everything else move to an authenticated status route.
- **Never reachable without a login, even in tokenless paper mode:** nothing can switch the
  account mode (process environment only, plus a restart) or set or clear the password
  (CLI only, ADR-0023). No route does either, in any mode, so an unauthenticated LAN user in
  paper can't change anything that matters for live.
- **No loopback exemption.** The LAN proxy `com.tradingsystem.wifi` forwards LAN traffic from
  127.0.0.1, so trusting loopback would open the app to the whole LAN.
- **The refresher's internal token:** the XSP backtest refresher, which reads
  `GET /api/market/bars` from the app, sends a separate random token. It is generated at
  install time (`scripts/install_backtest_refresh.py`) as a **0600 file**,
  `refresher.token`, in the secrets folder `~/Library/Application Support/TradingSystem/`
  (0700), which the app and the refresher read (amended 2026-12-22, as BACKEND built it in
  #179: files, not plist environment variables). It is rotated by reinstalling, compared in constant time, never logged, and accepted **only** on
  `GET /api/market/bars`: rejected on the WebSocket and on every other route.
- **A read-only monitor token** (added 2026-12-21; its scope decided by the PM the same day):
  for SYSTEM MAINTAINENCE's and TRADING MONITOR's checks, so they can watch live positions,
  equity, fees and stream health with real money.
  - **Accepted only on exact `(GET, path)` pairs** (no prefix matching; `{key}` is only
    `xsp_iron_fly` or `qqq_credit_spread`):
    - account and orders: `GET /api/positions`, `GET /api/account`,
      `GET /api/account/activities`, `GET /api/orders/latency`;
    - system: `GET /api/system/status` (the mode, the broker, the trader reason,
      `entries_blocked`; the switch check for live mode reads `mode: live` here, not from
      `/health`);
    - market: `GET /api/market/quotes` (confirmed on the list, 2026-12-22) and
      `GET /api/market/status`. **`GET /api/market/overview` is removed** (amended
      2026-12-22): BACKEND's read-only test found it fills the weekly-change cache and
      schedules the weekly candle refresh, so it isn't read-only;
    - journal: `GET /api/journal/day/{day}`;
    - strategies (all under `/api/strategies`): `GET ""` (the list), `/live-positions`,
      `/{key}`, `/{key}/record`, `/{key}/performance`, `/{key}/performance/paper`,
      `/{key}/pnl`, `/{key}/position`, `/{key}/positions`, `/{key}/risk`, and each
      strategy's sessions route (`/{key}/sessions`, named exactly in BACKEND's PR).
  - **Excluded although they are GETs:** `/{key}/backtest` (runs a backtest, with external
    data fetches, and saves it) and `/{key}/backtest/stream` (runs one too). Also left out,
    though read-only, because monitoring doesn't need them: `/directory`,
    `/{key}/performance/backtests`, `/{key}/backtest/last` and the backtest reports and
    their files. Every listed route must be **confirmed read-only by BACKEND's
    test** (no worker started, no refresh, no cache write); a route that fails that is
    removed from the list.
  - **Data exposure (accepted by the PM):** a token holder can read positions, balances
    and equity, account activities (fills and fees), strategy P&L and sessions. **The
    Alpaca account number and id are always masked** in `/api/account` and
    `/api/account/activities` (as the dashboard already shows them); no keys, tokens or
    session ids are ever returned.
  - **Everything else returns 403, even with the token:** every non-GET, the kill switch,
    settings, order routing, orders, activation, and the WebSocket.
  - **Rate-limited:** the token has its own request limit, 120 requests a rolling minute in
    #179 (`market/quotes` calls upstream APIs), so a looping monitor can't eat the broker or data budget.
  - Handled like the refresher's token: generated at install as a **0600 file**,
    `monitor.token`, in the same secrets folder; the app refuses a token file that others
    can read. Rotated by reinstalling, compared in constant
    time, never logged.
  - **Claude sessions never see its value:** SYSTEM MAINTAINENCE and TRADING MONITOR run
    `python -m scripts.monitor_get [PATH]` (BACKEND), which reads the token from a 0600 file,
    sends it only as a header, prints only the JSON body and refuses paths off the list. The
    token is never echoed, typed inline into a command or pasted into a session.
- **CSRF and cross-site WebSockets.** SameSite cookies ignore ports, so another app on the same
  host (PaperNest, a dev server) counts as "same-site". Every mutating request **and** the
  WebSocket upgrade therefore also checks the `Origin` (or `Referer`) against the Host
  allowlist and returns 403 on a mismatch. Logout is a POST.
- **Sessions:** server-side random session ids (not a signed client blob), stored hashed,
  **rotated at login** (no session fixation), invalidated on a password change, and kept
  across restarts (so an after-hours restart doesn't force a login in the middle of an
  emergency). An HttpOnly, SameSite=Strict cookie (Secure over HTTPS). Idle expiry **7
  days**, absolute 30 days: long enough that a login prompt rarely stands between the user
  and the Kill switch.
- **Brute force, without locking the user out:** **delay-based backoff, no hard lockout.**
  Each failure adds a delay (doubling, capped at 30 s) for that client key, with an alert on
  repeated failures. The client key is the peer address, or `X-Forwarded-For` **only** when
  the peer is the local proxy. A failing LAN client can't block a login from another key (the
  user's Tailscale address or the Mac itself). **Kill availability beats brute-force
  protection:** nothing in this design can keep the user from logging in and pressing Kill.
- **The Host allowlist (ADR-0001) stays,** as a second layer against DNS rebinding.

## Consequences and known limits

- **Plain HTTP on the LAN sends the password across Wi-Fi in clear.** Over Tailscale it is
  encrypted. For live, use Tailscale, or TLS through Caddy (ADR-0020's stack).
- The refresher needs its internal token configured; without it, the XSP backtest refresh
  can't read bars.
- SYSTEM MAINTAINENCE's open checks use `GET /health` (status and the two booleans); the mode and the version are on the authenticated status route.
- Tests (BACKEND):
  - live without a password refuses; paper without a password warns;
  - every mutating route and the WebSocket return 401 without a session;
  - an `Origin` mismatch returns 403 on a POST and on the WebSocket upgrade;
  - the refresher token works only on `GET /api/market/bars`;
  - the monitor token: a test **enumerates every registered route** and asserts the token
    is accepted only on the exact `(GET, path)` list and refused (403) everywhere else,
    including the excluded GETs, every write, the kill switch, settings, orders and the
    WebSocket; each listed route is shown read-only (no worker, refresh or cache write);
    responses carry no keys, tokens or unmasked account ids; the token's rate limit holds;
  - no bypass through the proxy's loopback;
  - the backoff: a failing LAN client can't delay the user's Tailscale login, and there is
    never a hard lockout;
  - the session id rotates at login and survives a restart;
  - `/health` returns only `status`, `trader` and `settings_writable`;
  - no route changes the mode or the password;
  - the password, its hash, session ids and the refresher token never appear in logs or
    responses.

## Where in the code (planned)

`backend/app/main.py` (the middleware and the startup check), a new `auth/` session module
and CLI script, `routers/` (the 401 path), the refresher's request header; the frontend's
login screen (FRONTEND).
