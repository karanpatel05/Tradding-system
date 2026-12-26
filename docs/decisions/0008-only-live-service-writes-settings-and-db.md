# ADR-0008: Only the live service writes the real `.env` and `trading.db`

> **Changed by [ADR-0029](0029-remove-order-routing-switch.md)** (approved 2026-12-26, not built):
> the order half of phase 2b is replaced by the arming rule; the database half stays open.

Status: **Accepted** for phases 1 and 2a. They merged as #61 (7cf4e69) and #62 (7314c3f) and
went live at the restart of 2026-12-03 23:42 ET onto 7b2f6c9, where `/health` showed
`trader: true` and `settings_writable: true`.
Phase 2b is **approved, not built**. It waits for one full day of
`settings_writable: true` on the live service. Its other precondition, the observer-start
alert (#57, a10dae7), is already on main.
Date: 2026-12-03 · Follows: ADR-0005 (single-trader lock)

## Context

Today two routes write the settings file. Both use `auth/routes.py::_upsert_env(_ENV_PATH, ...)`:

- `PUT /api/system/live-orders` writes `ENABLE_LIVE_ORDERS`;
- `PUT /api/auth/tastytrade` writes `TT_PROVIDER_SECRET` and `TT_REFRESH_TOKEN`.

Nothing else in `backend/app`, `backend/scripts` or `scripts/` writes it.

`_ENV_PATH` and `config.py`'s `env_file` are computed separately, and both resolve to
`<checkout>/backend/.env`.

Any backend started from the main checkout loads the **real** `.env`, and the tracked
"backend" preview does this. Through it, the preview can:

- rewrite `ENABLE_LIVE_ORDERS`, which the live service picks up at its next restart (the
  same class of incident as 2026-11-24);
- overwrite the live Tastytrade OAuth pair.

The #42 trader lock does not cover this. The lock is keyed by **database**, but the
`.env` file is shared across databases. The preview holds the lock on its own
`_preview.db`, so it counts as a trader. Paths can't tell it apart from the live
service either: the live worktree's `backend/.env` is a symlink to the same file.
The deciding signal must therefore be something only the live launcher sets.

For `trading.db`, the protections today are:

- tests refuse a URL that names `trading.db`;
- a second backend on the same file becomes an observer (#42).

There is a gap. `scripts/run_web.sh` and `config.py` both default to
`<checkout>/backend/trading.db`. A manual run from the main checkout while the live
service is down (a restart window) takes the lock and trades.

## Decision

### Phase 1: settings gate

If this phase fails closed, only settings saves are refused. It never affects trading.

1. **One owner of the settings path.** A new module, `backend/app/settings_file.py`,
   holds:
   - `env_path() -> Path | None`. It reads `APP_ENV_FILE` from the **process
     environment**:
     - set and non-empty: an absolute path, or a path relative to the **`backend/`
       directory** (the directory that holds the app package), never to the current
       working directory. `.env.preview` therefore means `backend/.env.preview`;
     - set and empty: load no file (`None`);
     - unset: `backend/.env`, today's behaviour.

     `config.Settings.model_config.env_file` and the writer both use it, so the
     reader and the writer can never point at different files.
   - `writes_allowed() -> tuple[bool, str]`. It returns true only when **all** of these
     hold:
     - `os.environ.get("TS_LIVE_SERVICE") == "1"`. This is process environment only,
       read like `TRADER_LOCK`. It is never a `Settings` field, so a line in `.env`
       can't switch writes on for every process that loads that file. `extra="ignore"`
       already drops it;
     - `not trader_lock.is_observer()`;
     - `env_path() is not None`.
   - `write_env(updates: dict[str, str]) -> None`. It is **the only writer** of the
     settings file:
     - it raises `SettingsReadOnly(reason)` unless writes are allowed;
     - otherwise it writes atomically to **`os.path.realpath(env_path())`**: a temp file
       in the target's directory with the target's current mode (0600 if the target is
       new), `fsync`, then `os.replace` onto the realpath.
     - It must never `os.replace` onto the live worktree's symlink. That would turn
       the symlink into a regular file, and the next `ln -sfn` in `run_live.sh` would
       silently throw away the saved settings.
     - **Bind-mounted file (the hosted stack).** `docker-compose.yml` mounts the single
       file `./backend/.env:/app/.env`, and `os.replace` onto a bind-mounted file fails
       with `EBUSY` (or `EXDEV`). When the target is a mount point
       (`os.path.ismount`), or `os.replace` raises `EBUSY` or `EXDEV`, `write_env`
       falls back to an **in-place write**: open the target `r+`, write the full new
       content, truncate to that length, `fsync`, and remove the temp file. This is
       not atomic, but it is the only option for a single-file bind mount and keeps
       the target's mode and owner. Mounting the directory instead is an alternative
       that SYSTEM MAINTAINENCE can choose later; the fallback keeps today's compose
       working.
     - Saves within a process are serialized with a lock, so two quick saves can't
       interleave.
2. **Routes.**
   - Delete `_ENV_PATH` and `_upsert_env` from `auth/routes.py`.
   - Both routes call `write_env`, and the order is always:
     1. the gate check (and, for live-orders, the existing open-trade 409);
     2. the disk write;
     3. the in-memory change.

     `tt_save` currently changes `s.tt_*` **before** it writes; that order is fixed
     here.
   - `SettingsReadOnly` maps to **409**: "Settings are read-only in this process (not
     the live service). Change them on the live service." Nothing changes, on disk or
     in memory.
3. **Visibility.** `/health` adds `"settings_writable": bool` and `settings_reason`.
   - Optional, for FRONTEND: the API tab disables the routing switch and the
     credentials form when `settings_writable` is false, and shows the 409 detail.
4. **Who sets the flag.**
   - `scripts/run_live.sh`: `export TS_LIVE_SERVICE=1`, next to the existing
     `DATABASE_URL` export.
   - `docker-compose.yml`: `TS_LIVE_SERVICE: "1"` on the backend, because the hosted
     `.env` is mounted read-write so that API-tab saves persist.
   - Nothing else sets it: not `run_web.sh`, not the preview, not tests.
5. **Preview.**
   - `.claude/launch.json` "backend" adds `APP_ENV_FILE=.env.preview`, which
     resolves to `backend/.env.preview` whatever the working directory is. A missing
     file means no file is loaded: pydantic-settings ignores a missing `env_file`.
   - The preview therefore never loads the live `.env` and never holds the live OAuth
     pair.
   - Add `backend/.env.preview` to `backend/.gitignore`.
6. **Tests.** `tests/__init__.py`:
   - runs `os.environ.pop("TS_LIVE_SERVICE", None)`;
   - sets `APP_ENV_FILE=""`, so tests load no `.env` at all;
   - keeps the existing guards.

   The conftest `_ENV_PATH` redirect is replaced by a fixture that points `env_path()`
   at a temp file. Tests that exercise a write opt in with `monkeypatch.setenv`.

### Phase 2a: no accidental `trading.db`

This phase carries no live risk.

- The default `database_url` in `config.py` becomes `backend/dev.db`, and so does the
  `DATABASE_URL` fallback in `scripts/run_web.sh`. `*.db` is already ignored.
- The live service is unaffected, because `run_live.sh` exports an explicit `DATABASE_URL`.
- Docker passes a Postgres URL.
- `backend/scripts/run_xsp_fly_backtest.py` already uses a temp DB, and no scheduled
  refresh script opens the app DB.

### Phase 2b: trading gate (approved, staged)

- A sqlite database whose file name is `trading.db` is opened as **trader** only when
  `TS_LIVE_SERVICE=1`. Otherwise the process starts as an **observer**, reusing #42's
  observer mode, with the reason "not the live service".
- This closes the restart-window gap, including an explicit `DATABASE_URL` typed by hand.
- Failure mode: if the installed launcher doesn't export the flag, the live service comes
  up as an observer and **nothing trades**. So it ships only after the steps below.

## Migration and order

1. **SYSTEM MAINTAINENCE.** Add `export TS_LIVE_SERVICE=1` to `run_live.sh` and the
   compose variable.
   - Reinstall the launcher with `install_autostart.sh` from an `origin/main` checkout.
     The installed launcher is a copy in Application Support.
   - This is harmless to the current code, which ignores the variable. Do it outside
     market hours, with the user's approval.
2. **BACKEND.** Phase 1 and phase 2a in one PR. The live service picks it up at the next
   approved restart. After the restart, check `/health`:
   - `trader: true`;
   - `settings_writable: true`;
   - `live_orders_enabled` unchanged.

   If `settings_writable` is false, step 1 didn't take. The only effect is that saves
   are refused, and trading continues.
3. **SYSTEM MAINTAINENCE.** Update `launch.json` and `.gitignore` (preview
   `APP_ENV_FILE`). This can ship with step 2, in a PR SYSTEM MAINTAINENCE owns.
4. **Phase 2b**, only if the user wants it. It goes in a separate PR, merged only after
   both of these:
   - at least one day on which `/health` showed `settings_writable: true` on the live
     service. That proves the launcher exports the flag;
   - the #42 follow-up "alert when the service starts as an observer" is on main.
     Without it, a live service that came up as an observer would fail silently.

   Check `trader: true` after the restart.

## User decisions (2026-12-03, relayed by the PM)

1. **Save gate: yes.** Only the live service and the hosted stack save routing and
   Tastytrade credentials. A manual run without `TS_LIVE_SERVICE=1` gets 409.
2. **Preview Tastytrade data: yes, none by default.** A developer who needs it adds a
   private pair to `backend/.env.preview`.
3. **Phase 2b: yes, staged.** It ships only after at least one day on which `/health`
   on the live service showed `settings_writable: true`. The review of this ADR added a
   second precondition: the observer-start alert follow-up from #42 is on main. Both
   preconditions apply (Migration step 4).

## Consequences

- Only the live service, and the hosted stack, can change routing or Tastytrade
  credentials from the UI.
- A manual local run (`run_web.sh`, `uvicorn`) gets 409 on those two saves unless the
  developer sets `TS_LIVE_SERVICE=1` on purpose. Settings for a manual run are edited in
  its own `.env` with a text editor.
- The preview has no Tastytrade data by default. A developer who needs data puts their
  own pair in `backend/.env.preview` in their worktree.
- An observer can never write settings, even with the flag.
- Non-atomic truncate-then-write goes away on the Mac (the atomic replace), so a crash
  mid-save can no longer leave an empty `.env`. The hosted single-file bind mount keeps
  an in-place write, now with `fsync`.
- The atomic write keeps the target's mode. The live `.env` is already 0600. A new file,
  or one whose mode can't be read, is created at 0600, so the first save can tighten a
  looser mode. That is intended, because the file holds secrets.

## Tests (QA pins them; BACKEND writes them with the change)

- Without the flag, both routes return 409. The temp `.env` stays byte-identical and the
  in-memory `Settings` are unchanged. This covers `tt_save` **and** live-orders.
- With the flag and in observer mode: **503** (the #42 observer middleware refuses
  non-GET requests before the route runs), and nothing written. A unit test of
  `writes_allowed()` and `write_env()` in observer mode checks the refusal directly.
- The flag written in the `.env` file (not in the process environment) is ignored.
- The write goes through a symlink:
  - the target file is updated;
  - the symlink is still a symlink;
  - the mode stays 0600;
  - no temp file is left behind.
- Bind-mount fallback: with `os.replace` patched to raise `EBUSY`, and separately with
  `os.path.ismount` returning true:
  - the target holds the new content;
  - its mode and inode are unchanged (an in-place write);
  - no temp file is left behind.
- `APP_ENV_FILE=.env.preview` resolves to `backend/.env.preview` from at least two
  different working directories (the repo root and `/`). An absolute path is used
  as given.
- `config.Settings` and `write_env` resolve the same path: default, `APP_ENV_FILE` set,
  and `APP_ENV_FILE=""`.
- Exactly one settings writer exists in `backend/app`: an AST or grep test finds no
  other writes to `.env`.
- `test_preview_config.py`:
  - the preview never sets `TS_LIVE_SERVICE`;
  - its `APP_ENV_FILE` is not `backend/.env`;
  - `Settings` built from its environment load no live-looking `.env` values.
- `tests/__init__.py` leaves `TS_LIVE_SERVICE` unset and `APP_ENV_FILE` empty. A guard
  test checks this.
- Phase 2a: the default `database_url` and the `run_web.sh` fallback don't name
  `trading.db`.
- Phase 2b, if built:
  - `trading.db` without the flag → observer, with reason "not the live service";
  - with the flag → trader;
  - another file name → unchanged.

## Files

| File | Owner | Phase |
| --- | --- | --- |
| `backend/app/settings_file.py` (new), `config.py`, `auth/routes.py`, `routers/system.py`, `main.py` (`/health`) | BACKEND | 1 |
| `backend/tests/__init__.py`, `conftest.py`, new `test_settings_file.py` | BACKEND (QA pins) | 1 |
| `backend/app/config.py` (default DB) | BACKEND | 2a |
| `backend/app/engine/trader_lock.py` | BACKEND | 2b |
| `scripts/run_live.sh`, `scripts/run_web.sh` (fallback DB), `docker-compose.yml`, `.claude/launch.json`, `backend/.gitignore` | SYSTEM MAINTAINENCE | 1, 2a |
| `frontend/src/components/ApiTab.jsx` (optional disable state) | FRONTEND | 1 |
| `docs/process/testing.md` (gap 1 → catalog row) | QA | after the merge |
| `docs/architecture/overview.md` §8–§10 | ARCHITECT | after the merge |
