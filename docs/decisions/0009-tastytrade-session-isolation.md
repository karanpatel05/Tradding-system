# ADR-0009: Tastytrade session isolation

Status: **Accepted**. The dead settings were removed in #61 (7cf4e69), the
`SESSION_STORE_PATH` export in #62 (7314c3f), and QA corrected gap 2 in
`docs/process/testing.md` in #58 (5730835). All of it has been live since the restart of
2026-12-03 23:42 ET.
Item 5, the concurrent-session check, is planned as a user-run script at the open; the
result is pending.
Date: 2026-12-03 · Follows: ADR-0005, ADR-0008

## Context: what is actually shared (checked on `origin/main` 8bc18fa)

QA's open gap 2 says every backend shares `backend/.session_store.json`, so one process
can disturb another's Tastytrade session. The code shows something different.

- **Nothing reads or writes `.session_store.json`.** `config.py` still declares
  `persist_session` and `session_store_path`, and `run_live.sh` exports
  `SESSION_STORE_PATH`. No code in `backend/app` uses either. Both are leftovers from
  the pre-IBKR login flow (2026-06). The file doesn't exist in the repo's `backend/`,
  which is where `run_live.sh` points it.
- **Each process has its own session, in memory.** `tastytrade/session.py` builds one
  SDK `Session(provider_secret, refresh_token)` per process. The SDK (12.4.1) mints a
  short-lived access token with `grant_type=refresh_token` and keeps it in memory.
  It **never replaces the refresh token**: `Session.refresh` stores only
  `access_token`. Nothing is written to disk in `tastytrade/`, `providers/` or
  `marketdata/`.
- **Processes therefore can't overwrite or invalidate each other's session through a
  file today.** Two things really are shared:
  1. **The OAuth pair in the real `.env`.** The credential save (`PUT
     /api/auth/tastytrade`) can overwrite it from any process that loaded that file,
     a preview included. ADR-0008 closes that.
  2. **Use of the same pair at Tastytrade.** A preview or observer on the live pair
     mints its own access tokens and opens its own DXLink connection. Whether
     Tastytrade limits concurrent access tokens or streamer connections for one grant
     is **unverified**. Nothing in the code or the SDK documents a limit, and none has
     been observed.

## Decision

1. **Remove the dead persistence settings (BACKEND).**
   - Delete `persist_session` and `session_store_path` from `config.py`, along with
     their comment.
   - Keep `.session_store.json` in `.gitignore`, so a stale copy is never committed.
2. **Remove the dead export (SYSTEM MAINTAINENCE).** Drop
   `export SESSION_STORE_PATH=...` from `scripts/run_live.sh`. This is harmless in either
   order, because `extra="ignore"` drops the unknown variable. Do it in the same
   launcher change as ADR-0008 step 1.
3. **Only the live service holds the live pair.** This comes with ADR-0008:
   - the preview loads `backend/.env.preview`, not the real `.env`;
   - tests load no `.env` and blank `TT_*`;
   - only the live service can save the pair.

   An observer on the main checkout still loads the real `.env`, so it reads with the
   live pair. That is accepted for now, pending item 5.
4. **Rule for any future persistence.** If Tastytrade session state is ever persisted
   again (for example, to cache the access token across restarts):
   - the store is **per process**: its path comes from the database realpath, next to
     `<db>.trader.lock`, never one shared path;
   - **only the trader writes it**;
   - observers, previews and tests never do.

   A design that breaks this needs a new ADR.
5. **Concurrent-session limit: a QA task, not a code change.**
   - QA checks, outside market hours, whether a second process on the live pair
     (minting a token and opening a DXLink stream) affects the first. The test: the
     live service's quote freshness and `probe` status, before and after.
   - If it does, a follow-up design makes observers skip the shared streamer. Their
     reads then degrade to "market data unavailable", rather than competing with the
     trader.

## Migration

- No data migration: the store file isn't used.
- BACKEND's config deletion ships in the ADR-0008 phase 1 PR.
- SYSTEM MAINTAINENCE's export removal ships in the ADR-0008 launcher change.
- Both are safe to deploy in either order.

## Consequences

- QA's gap 2 wording in `docs/process/testing.md` should be corrected. QA owns that
  file. The new wording: "the preview loads the live OAuth pair from the real `.env`
  and could overwrite it" (closed by ADR-0008), plus "concurrent use of one pair at
  Tastytrade is unverified" (item 5). The file doesn't share a session store.
- ADR-0005's consequence line about `.session_store.json` is corrected to point here.
- No change to the live trader, the trader lock or observer mode.

## Tests (QA pins them)

- `Settings` has no `persist_session` or `session_store_path` field, and nothing in
  `backend/app` references `session_store`. This is a grep test.
- `get_tt_session()` returns a process-local object. Building it writes no file: run it
  in a temp working directory and check that no new files appear.
- `tests/__init__.py` blanks `TT_PROVIDER_SECRET` and `TT_REFRESH_TOKEN`. This already
  exists; keep it pinned.
- Covered by ADR-0008: the preview never loads the real `.env`, and only the live
  service writes the pair.
- Item 5 is a manual check recorded in `testing.md`, not an automated test.

## Files

| File | Owner |
| --- | --- |
| `backend/app/config.py` | BACKEND |
| `scripts/run_live.sh` | SYSTEM MAINTAINENCE |
| `docs/process/testing.md` (gap 2 wording, item 5 check) | QA |
| `docs/decisions/0005-single-trader-lock.md` (consequence line) | ARCHITECT, in this PR |
