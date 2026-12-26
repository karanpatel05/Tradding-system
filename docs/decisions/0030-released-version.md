# ADR-0030: The live service runs the released version, and only an approved restart changes it

Status: **Approved** by the user (2026-12-26, via the PM: "Yes, same version"); not built.
· Code read at `main` 50d5aaa.

This replaces the team rule from 2026-11-20 that every restart serves the newest `main`. It
changes ADR-0007.

## Context

`scripts/run_live.sh` fetches the newest `origin/main` at every start and runs it. launchd
starts it after a restart, but also after a crash, a reboot or a login. So code that is merged
but not released can go live by accident, in market hours, with nobody watching.

Holding merges until just before a restart avoids this only while everyone remembers. It also
keeps approved work waiting.

## Decision

**The released version is one commit, recorded on the Mac. Every start runs that commit.** Only
SYSTEM MAINTAINENCE's release command changes the record, on the user's OK.

### 1. The record

- **Where:** `released` in `~/Library/Application Support/TradingSystem/`, next to the installed
  launcher. It isn't in the repo, so no branch switch, merge or other session changes it.
- **What it holds:** one line, the full 40-character commit id. The file is 0600.
- **How it's written:** to a temporary file in the same folder, flushed to disk, then renamed
  over the old one. A crash or power cut leaves either the old record or the new one, never half
  of one.
- **History:** `releases.log` gets one line per change: time, old commit, new commit, reason.
- **Keeping the commits:** each release also gets a local git reference,
  `refs/releases/<commit>`, so git's clean-up can't remove a version we may go back to.

### 2. What the launcher does at every start

1. Reads the record. It doesn't contact GitHub, so a start needs no network.
2. Checks that it is a full commit id and that the commit exists in the repo.
3. Puts the live checkout (`<repo>-live`) on that commit, discarding local edits as today.
4. Reinstalls frontend packages or rebuilds the UI only if the commit changed. A crash or reboot
   changes nothing, so it does neither.
5. Logs `serving released <commit>` and starts the app as today.

**If the record is missing, damaged or names a commit that isn't there,** the launcher starts
the version that ran last, and never the newest `main`.

- The version that ran last is the commit the live checkout is on. Only the launcher moves that
  checkout, so it needs no second record that could be wrong too.
- It passes the problem to the app, which alerts and shows it in `/api/system/status`.
- It doesn't repair the record. SYSTEM MAINTAINENCE does, with the release command.
- If the live checkout can't be read either, the service doesn't start and the log says why.
  Guessing a version for a real-money service would be worse.

### 3. What the app shows

`/api/system/status` gains `release: {running, recorded, problem}`. `running` is the commit the
process was started from. TRADING MONITOR checks that the two match and that there is no problem.
Today the running commit appears only in the launcher's log.

### 4. Everything else that uses the live checkout

| What | Effect |
| --- | --- |
| The backtest refresh job | It runs its scripts from the live checkout, so it moves with a release and not before. Its install steps don't change |
| `scripts.monitor_get` | The same |
| The installed launcher | A separate copy. It changes only when `install_autostart.sh` is run, which also restarts the service, so it counts as a restart |
| `.venv` (Python packages) | **Not part of the released version.** One folder is shared by the live service, the refresh job and development. See below |
| The database | Not part of it either. Going back a version doesn't undo a database change |

**Python packages.** The release command compares the installed packages with the target commit's
`constraints.txt`. If they differ, it stops and lists them. SYSTEM MAINTAINENCE installs them as
part of the approved restart. Until each release has its own `.venv`, nobody installs packages
into the shared one at any other time, because the next crash or reboot would run with them.

### 5. The release command

`scripts/release_live.sh`, run only by SYSTEM MAINTAINENCE.

- **`status`** shows the recorded, running and newest commits, and what is merged but not released.
- **`release <commit>`** moves to a new version:
  1. It fetches, then checks that the commit is on `origin/main` and that the packages match.
  2. It lists the pull requests this puts live. The user's OK names this commit.
  3. It checks the restart window (ADR-0007) through `/api/market/status`. If it can't read it,
     it refuses.
  4. It saves the old commit as `released.previous`, writes the new record and restarts the
     service, in one step. A record written earlier would go live at the next crash.
  5. It waits for the app and reports: the log line, `trader: true`, and `running` equal to
     `recorded`. No answer yet can also mean the app is waiting for the network.
- **`rollback`** does the same with `released.previous`. It works without GitHub.
- **A plain restart** runs the same version. It still needs the user's OK and the restart window.

**Rolling back needs the user's OK too.** SYSTEM MAINTAINENCE asks for it together with the
release: "release X, and go back to Y if the checks fail". A pull request that changes the
database in a way the previous version can't read must say so. Then rollback isn't offered.

### 6. Merging and releasing are now separate

- A merge no longer changes what runs. The merge hold ends once this is live.
- Each release is described as "from commit X to commit Y", with its pull requests.
- An urgent fix that must go out without other merged work still needs a commit on `main` that
  contains only what should go live. So `main` should stay releasable.

## The first switch-over

It changes only the launcher. The app keeps running the same commit.

1. **Rehearse** in a throwaway folder: a temporary repo, a stand-in for `run_web.sh`, and no real
   keys, database or port. Run every case under "Tests".
2. **Back up** the installed launcher and the LaunchAgent file.
3. **Record the commit that is running now,** read from the live checkout and compared with the
   last `serving` line in the log.
4. **Install the new launcher** from a checkout of the merged commit, on the user's OK, inside
   the restart window. Installing restarts the service.
5. **Check:** the log says `serving released` with the same commit as before, `trader: true`, and
   the backtest job still runs.
6. **Prove it:** restart once more while `origin/main` is ahead, and confirm that the same commit
   comes back.
7. **To undo:** put the old launcher and LaunchAgent file back and restart. That also brings back
   "newest `main`", so the merge hold must still be on.

An old copy of `install_autostart.sh` would silently bring the old behaviour back. The log line
(`serving released` or `serving origin/main`) shows which launcher is running.

## Order

**Before the order guard (ADR-0029, PR A).** The full order: Kill fix, startup retry, **this**,
the guard, a full QQQ day, then the switch's removal.

- It is small, and it changes no trading code: the launcher, one new script, and a read-only
  status field.
- The guard's restart is the riskiest one planned. With this in place, a crash during it can't
  bring in other merged work, and going back is one command.

| PR | Who | What |
| --- | --- | --- |
| 1 | BACKEND | The `release` status field and the alert. Harmless with today's launcher |
| 2 | SYSTEM MAINTAINENCE | The launcher, the release command, their tests, and the documents below |

PR 1 goes live first, in the same restart as the startup retry if both are ready. PR 2's
switch-over is its own restart.

**PR 2 updates these,** because they describe what runs today: ADR-0007's context,
`docs/architecture/overview.md` (sections 1 and 9), `README.md` (Running and operations), and the
comments in `run_live.sh` and `install_autostart.sh`.

## Tests

Run against temporary repos in CI, with no network:

- `main` moves ahead, and a restart still serves the released commit;
- the record is missing, empty, cut short, not a commit id, or names an unknown commit: the last
  version starts and the problem is reported;
- the record and the live checkout are both unusable: nothing starts;
- a write interrupted at each step leaves a complete old or new record;
- the same commit starts without a rebuild or a package install;
- `release` refuses a commit that isn't on `origin/main`, packages that don't match, a closed
  restart window and an unreadable window;
- `rollback` returns to the previous commit with GitHub unreachable.

## What this doesn't do

- It doesn't pin the Python packages or the database.
- It doesn't check that a release is good. Review, tests and SYSTEM MAINTAINENCE's checks do that.
- It doesn't cover the hosted (Docker) setup, which is parked.
