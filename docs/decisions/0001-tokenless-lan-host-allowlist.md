# ADR-0001: Tokenless LAN access, protected by a Host allowlist

Status: Accepted · Date: 2026-11-28 (token removed), 2026-12-01 (Host guard)
**Amended by [ADR-0023](0023-password-login-for-live.md) (2026-12-21):** live (real-money) mode
requires a password login, reversing tokenless access for live; paper mode may stay tokenless.
Source: commit 1285647, PR #21

## Context

The console and API used to require a shared app token. The user wants to operate the
console from their own devices on the home network without one. Commit 1285647 removed
the token from every trading control:

- the kill switch;
- activate and stop;
- order routing;
- clear-halt;
- the Tastytrade credentials writer;
- account reads.

The user confirmed this was intended.

Without a token, the only browser-side protection left was an origin check that accepts
`Origin == Host`. A DNS-rebinding page passes that check. It is served under the
attacker's own name, which is later re-pointed at the Mac. Any web page opened on the
LAN could then operate the trading controls.

## Decision

- Keep LAN access tokenless. This is the user's choice, not a bug.
- Close the DNS-rebinding path with `HostGuardMiddleware`. It runs first, for HTTP and
  WebSocket requests, and accepts a `Host` only when it is one of these:
  - an IP address;
  - `localhost` or `*.localhost`;
  - `*.local`;
  - a name listed in `ALLOWED_HOSTS`. `*` disables the check.

  Anything else gets 400, or close code 1008 on a WebSocket.
- Remote access goes through the Docker stack: Caddy with TLS and Basic Auth, and
  `ALLOWED_HOSTS` set to `SITE_ADDRESS`.

## Consequences

- Anyone on the LAN can operate the trading controls. LAN mode is only for a trusted
  network, and the README says so.
- Opening the app by any other name needs that name added to `ALLOWED_HOSTS`, followed
  by a restart. Examples: a router `.lan` name, a Tailscale name.
- Reviews must not flag the missing token as a defect. A proposal to bring back
  authentication is a new decision for the user.

## Where in the code

- `backend/app/auth/host_guard.py`;
- `backend/app/main.py`: middleware order and `check_browser_origin`;
- `backend/app/config.py`: `allowed_hosts`;
- `docker-compose.yml`;
- `tests/test_host_guard.py`, `tests/test_browser_origins.py`.
