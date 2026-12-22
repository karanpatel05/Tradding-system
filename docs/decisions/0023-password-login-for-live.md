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
  activation. Only `GET /health` stays open (read-only, nothing sensitive).
- **No loopback exemption.** The LAN proxy `com.tradingsystem.wifi` forwards LAN traffic from
  127.0.0.1, so trusting loopback would open the app to the whole LAN. The XSP backtest
  refresher, which reads `GET /api/market/bars` from the app, uses a separate internal token
  from its own process environment, accepted only on that read-only route.
- **Sessions:** an HttpOnly, SameSite=Strict cookie (the CSRF guard for the mutating POSTs;
  Secure over HTTPS), an idle expiry and logout; a password change invalidates every
  session.
- **Brute force:** a per-IP backoff and lockout after repeated failures, with an alert.
- **The Host allowlist (ADR-0001) stays,** as a second layer against DNS rebinding.

## Consequences and known limits

- **Plain HTTP on the LAN sends the password across Wi-Fi in clear.** Over Tailscale it is
  encrypted. For live, use Tailscale, or TLS through Caddy (ADR-0020's stack).
- The refresher needs its internal token configured; without it, the XSP backtest refresh
  can't read bars.
- SYSTEM MAINTAINENCE's checks use `GET /health` only, which stays open.
- Tests (BACKEND): live without a password refuses; paper without a password warns; every
  mutating route and the WebSocket return 401 without a session; the refresher token works
  only on its route; no bypass through the proxy's loopback; lockout; the password and its
  hash never appear in logs or responses.

## Where in the code (planned)

`backend/app/main.py` (the middleware and the startup check), a new `auth/` session module
and CLI script, `routers/` (the 401 path), the refresher's request header; the frontend's
login screen (FRONTEND).
