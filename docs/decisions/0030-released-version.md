# ADR-0030: The live service runs the released version, and only an approved restart changes it

Status: **Approved** by the user (2026-12-26, via the PM: "Yes, same version"); not built.
· Code read at `main` 50d5aaa.

This replaces the team rule from 2026-11-20 that every restart serves the newest `main`. It
changes ADR-0007.

## Context

`scripts/run_live.sh` fetches the newest `origin/main` at every start and runs it. macOS starts it
after a restart, but also after a crash, a reboot or a login. So code that is merged but not
released can go live by accident, in market hours, with nobody watching.

**The goal is small:** a crash or reboot starts the same version as before.

## Decision

### 1. The record

One file, `released`, in `~/Library/Application Support/TradingSystem/`. It holds two commit ids: the
released one and the one before it. It is replaced in one step (temporary file, flush, rename), so it
is never half written.

### 2. The launcher

At every start it reads the record, puts the live checkout on that commit and starts the app. It no
longer contacts GitHub. Everything else stays as today, including the UI build, which runs only when
the commit changed.

**If the record is missing, damaged or names a commit that isn't there,** it starts the commit the
live checkout is already on, and never the newest `main`. That is normally the version that ran last.
It passes the problem to the app, which alerts. If the checkout can't be read either, nothing starts
and the log says why.

### 3. The release command

`scripts/release_live.sh`, run only by SYSTEM MAINTAINENCE, on the user's OK for a named commit.

- **`release <commit>`:**
  1. checks that the commit is on `origin/main`, and lists the pull requests it puts live;
  2. checks that the restart window (ADR-0007) is open and that no backtest refresh is running;
  3. as its **last step**, writes the record and restarts the service.
- **`rollback`** does steps 2 and 3 with the previous commit. It asks neither GitHub nor the app. **A running
  backtest refresh doesn't stop a rollback;** it only warns.
- **`status`** shows the released, previous and newest commits. If the record differs from what is
  running, it says so plainly: "next start runs <commit>".

The window comes from the app's calendar module and the clock, never from the running app, because a
broken version doesn't answer. Rolling back while the window is closed (09:30 ET to the close + 65
minutes, not only market hours) takes an explicit option and the user's OK for that rollback. Even
then, a rollback isn't started from 09:40 ET, so it can't run into 09:45–09:50 (a restart can take
minutes, with a UI build); nothing is started until 09:50. For the same reason a release isn't
started from 09:15 ET, so a restart can't still be running at the open; from 09:15 a rollback
counts as inside the closed window (`--closed-window` and the user's OK).

Releasing the commit that is already released doesn't change the record, so the way back isn't lost.

SYSTEM MAINTAINENCE asks for the rollback OK together with the release: "release X, and go back to Y if
the checks fail".

### 4. What the app shows

`/api/system/status` gains `release: {running, recorded, problem}`, from environment variables the
launcher sets. They show what the last start did, so `problem` tells when it couldn't use the record.
They don't show a record changed since then; `release_live.sh status` does.

## The remaining case, accepted

If the command dies **before** it writes the record, nothing has changed. If it dies **after**, or the
restart fails, the old version keeps running and the next start brings up the new one. That could be a
crash in market hours.

**This is acceptable.** The gap is about a second. The user has already approved that version. If the
restart fails, the command puts the old record back and says so. If the command itself was killed,
the app can't show it. `release_live.sh status` does: SYSTEM MAINTAINENCE runs it after every release,
and TRADING MONITOR runs it each evening. SYSTEM MAINTAINENCE then finishes the
release or rolls it back the same evening, never leaving it overnight. Closing the gap completely takes more
machinery than it is worth.

## Limits

- **Not part of the released version:** the Python packages (one `.venv` is shared with
  development), `backend/.env` and `.env.live`, and the database. A change to any of them takes effect at
  the next start, or at once. So only SYSTEM MAINTAINENCE installs packages, as part of an approved
  restart, and edits by hand need the user's OK. Rollback doesn't undo a database change; a pull
  request that can't be rolled back must say so.
- **The UI:** if its build fails, the previous build is served, as today.
- **The backtest job** runs from the live checkout, so it moves with a release.

## The first switch-over

It changes only the launcher. The app keeps running the same commit.

1. Rehearse with SYSTEM MAINTAINENCE's method: a shared clone and a temporary live folder, with no
   real keys, database or port.
2. Back up the installed launcher and the LaunchAgent file.
3. Write the record with the commit that is running now, and lock the live checkout
   (`git worktree lock`) so clean-ups don't remove it.
4. Install the new launcher, on the user's OK, inside the restart window. This restarts the service.
5. Check the usual things, and that the same commit came back.
6. Restart once more while `origin/main` is ahead, and confirm the same commit again.

To undo it, put the two backups back, rename the record (`released` → `released.undone`) so a later
reinstall can't bring back a stale commit, and restart. "Newest `main`" is then back too, so the merge hold
must still be on. Once this is live, the hold ends.

## Order

After the startup retry. **It doesn't hold up the order guard:** if this isn't approved and built when A1
(ADR-0029) is ready, A1 goes first, with today's merge hold and SYSTEM MAINTAINENCE's rehearsed
rollback.

| PR | Who | What |
| --- | --- | --- |
| 1 | BACKEND | The status field and the alert. Goes live with any earlier restart |
| 2 | SYSTEM MAINTAINENCE | The launcher, the release command and their tests. Also ADR-0007, `overview.md` (sections 1 and 9), `README.md` and the script comments, which describe today's behaviour |

## Tests

On temporary repos, with no network and stand-ins for the clock and the restart:

- `main` moves ahead, and a start still serves the released commit;
- a missing, damaged or unknown record starts the commit in the checkout and reports it;
- the command killed before the write changes nothing; a failed restart puts the old record back;
- `release` twice, then `rollback`, goes back to the right commit;
- `rollback` works with GitHub and the app both unreachable;
- `release` refuses a commit not on `origin/main`, a closed window and a running refresh.

## Left for later, only if needed

Keeping built screens per version, checking packages and screens in the status, restarting the
backtest job's loop, clearing a leftover git lock file, and a separate `.venv` per release.
