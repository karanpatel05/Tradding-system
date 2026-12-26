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

**The released version is one commit, recorded on the Mac. Every start runs that commit.** It
changes only when SYSTEM MAINTAINENCE runs the release command, on the user's OK.

### 1. What is kept on the Mac

All of it is in `~/Library/Application Support/TradingSystem/`, next to the installed launcher and
outside the repo. Every file is 0600. All but the log, which only grows, are replaced in one step: written to a temporary file,
flushed to disk, then renamed. A crash or power cut leaves the old file or the new one, never half
of one.

| File | What it holds | Who writes it |
| --- | --- | --- |
| `released` | The released commit and the one before it, so both always change together | The launcher only |
| `release-request` | A move to another commit, valid for 2 minutes | The release command |
| `last-started` | The commit the launcher last started the app with | The launcher only |
| `ui/<commit>/` | The built screens for the released commit and the one before it | The release command |
| `releases.log` | One line per change: time, old commit, new commit, reason | The launcher only |

Each release also gets a local git reference, `refs/releases/<commit>`, created before anything
names that commit. The launcher starts only commits that have one, so a stray or hand-written
commit id is refused.

### 2. What the launcher does at every start

1. **Reads `released`.** It doesn't contact GitHub or npm, so a start needs no network.
2. **Looks for a release request.** It accepts one only if it is less than 2 minutes old, names the
   current released commit as its starting point, and has its reference and built screens. Anything
   else is ignored, removed and reported.
3. **Puts the live checkout on the chosen commit,** always by force, and copies in that commit's
   built screens. It never builds or installs packages.
4. **For an accepted request,** it now writes the new `released` record and removes the request.
5. Writes `last-started`, logs `serving released <commit>` and starts the app as today. The `.env`
   link and the removal of `.env.live` stay exactly as they are.

**Why the launcher changes the record, not the release command.** A command that wrote the record
and then restarted could die in between. The service would keep running the old version, and the
next crash would release the new one with nobody watching. This way an interrupted release leaves
only a request that expires. If the launcher is interrupted, the record still names a complete
version, and the next start puts everything back to it.

**If the record is missing, damaged or names a commit that can't be started,** the launcher starts
the one in `last-started`, and never the newest `main`.

- The problem goes to the app, which alerts and shows it. SYSTEM MAINTAINENCE repairs the record.
- The live checkout itself isn't used as a guide. Sessions work in that folder, and a checkout can
  be on a commit that never started.
- If `last-started` can't be used either, the service doesn't start and the log says why. Guessing a
  version for a real-money service would be worse.

**If the screens for a commit are missing or incomplete,** trading matters more. The service starts
with the other kept copy, if there is one, and reports the mismatch. A copy counts as complete only
with the stamp written after a successful build.

**The live checkout is protected:** `git worktree lock` stops clean-ups from removing it. If it is
gone anyway, the launcher makes it again from the released commit. A git lock file left by a power
cut is removed when no git process holds it. Git hooks are off for these steps.

### 3. What the app shows

`/api/system/status` gains `release: {running, recorded, screens, packages_match, problem}`:

- `running` is the commit the process was started from, and `screens` is the one the dashboard was
  built from;
- `packages_match` compares the installed Python packages with that commit's `constraints.txt`.

TRADING MONITOR checks that the three commits are equal and that there is no problem. Today the
running commit appears only in the launcher's log, and a dashboard from another version isn't
reported anywhere.

### 4. Everything else that uses the live checkout

| What | Effect |
| --- | --- |
| The backtest refresh job | It runs its scripts from the live checkout, so it moves with a release and not before. A release waits for a running refresh, then restarts the job, because its loop keeps the old script open |
| `scripts.monitor_get` | The same checkout, so the same version |
| The installed launcher | A separate copy. The installer takes it from the released commit, checks the restart window and restarts the service, so it counts as a restart |
| `.venv` (Python packages) | **Not part of the released version.** One folder is shared by the live service, the refresh job and development. See below |
| `backend/.env` and `.env.live` | Not part of it. An edit takes effect at the next start, a crash included, so edits by hand need the user's OK. A pull request that adds or renames a setting says so |
| The database | Not part of it. Going back a version doesn't undo a database change |

**Python packages.** A release refuses if the installed packages differ from the target commit's
`constraints.txt`, and lists them. Starting never refuses for this; it only reports. Only SYSTEM
MAINTAINENCE installs packages, as part of an approved restart. Until each release has its own
`.venv`, nobody installs into the shared one at any other time.

### 5. The release command

`scripts/release_live.sh`, run only by SYSTEM MAINTAINENCE.

- **`status`** shows the recorded, running and newest commits, and what is merged but not released.
- **`release <commit>`** moves to a new version:
  1. It fetches, then checks that the commit is on `origin/main` and that the packages match.
  2. It lists the pull requests this puts live. The user's OK names this commit.
  3. It builds the screens in a temporary checkout, while the service keeps running, and keeps them
     only if the build succeeds.
  4. It checks the restart window (ADR-0007) through `/api/market/status`, that no backtest refresh
     is running, and that the service is loaded. If any check fails or can't be read, it refuses.
  5. It writes the request and restarts the service. If the restart command fails, it removes the
     request, and nothing has changed.
  6. It reports what it finds: the log line, `trader: true`, and the three commits equal. No answer
     yet can also mean the app is waiting for the network.
- **`rollback`** requests the previous commit in the same way. Its screens are kept, so it needs no
  build, no GitHub and no npm. A running refresh only gives a warning.
- **Releasing the commit that is already released** changes nothing, so the way back is never lost.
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

1. **Rehearse** with SYSTEM MAINTAINENCE's method: a shared clone of the repo and a temporary live
   folder, with no real keys, database or port. For the offline cases, GitHub points at an address
   that doesn't exist. Run every case under "Tests".
2. **Back up** the installed launcher and the LaunchAgent file, under names that say what they are.
3. **Set the starting point:** the commit that is running now, read from the live checkout and
   compared with the last `serving` line in the log. Create its reference, copy its built screens,
   write `released` and `last-started`, and lock the live checkout.
4. **Install the new launcher** from the merged commit, on the user's OK and inside the restart
   window. This once, it can't come from the released commit. Installing restarts the service.
5. **Check:** the log says `serving released` with the same commit as before, the usual restart
   checks pass (account mode, account check, `trader: true`, market data, both strategies' state),
   and the backtest job still runs.
6. **Prove it:** restart once more while `origin/main` is ahead, and confirm that the same commit
   comes back.
7. **To undo:** put the two backups back and restart. That also brings back "newest `main`", so the
   merge hold must still be on.

The support folder also holds an older launcher (`run_local_release.sh`) and an older LaunchAgent
file. Either would start the wrong version, on the paper database. Nothing uses them. Moving them to
`retired-launchagents/` is the user's decision.

## Order

**Before the order guard (ADR-0029, A1).** The full order: Kill fix, startup retry, **this**, A1, a
full QQQ day, A2, then the switch's removal. The Kill fix and the startup retry still use today's way
of going back. From A1 on, only the release command is used.

- It changes no trading code: only the launcher, one new script and a read-only status field. The
  review made it larger than first planned, but each piece can be rehearsed without the live service.
- The guard's restart is the riskiest one planned. With this in place, a crash during it can't
  bring in other merged work, and going back is one command.

| PR | Who | What |
| --- | --- | --- |
| 1 | BACKEND | The `release` status field and the alert. Empty and harmless with today's launcher |
| 2 | SYSTEM MAINTAINENCE | The launcher, the release command, their tests, and the documents below |

PR 1 goes live first, in the same restart as the startup retry if both are ready. PR 2's
switch-over is its own restart.

**PR 2 updates these,** because they describe what runs today: ADR-0007's context,
`docs/architecture/overview.md` (sections 1 and 9), `README.md` (Running and operations), and the
comments in `run_live.sh` and `install_autostart.sh`.

## Tests

Run against temporary repos in CI, with no network:

- `main` moves ahead, and a restart still serves the released commit;
- the record is missing, empty, cut short, not a commit id, names an unknown commit or one without a
  reference: `last-started` runs and the problem is reported;
- `released` and `last-started` are both unusable: nothing starts;
- **an interrupted release:** the command is killed after writing the request, or the restart fails.
  An old request, or one from the wrong starting point, is ignored;
- **an interrupted launcher:** it is killed at each step, and the next start reaches a complete
  version with matching screens;
- `release` of the same commit twice, and `rollback` afterwards, still goes back correctly;
- a failed or interrupted UI build is never served, and `rollback` works with GitHub and npm both
  unreachable, even when the frontend packages differ;
- the live checkout is deleted, or holds a leftover git lock file;
- `release` refuses a commit that isn't on `origin/main`, packages that don't match, a running
  refresh, a closed or unreadable restart window, and a service that isn't loaded.

The tests replace the source of the restart window and the package list directly. The real command
has no setting for that, because a stray one could open the window.

## What this doesn't do

- It doesn't pin the Python packages or the database.
- It doesn't check that a release is good. Review, tests and SYSTEM MAINTAINENCE's checks do that.
- It doesn't cover the hosted (Docker) setup, which is parked.
