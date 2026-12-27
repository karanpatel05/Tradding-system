# ADR-0007: Changes reach `main` only by pull request

> **Changed by [ADR-0030](0030-released-version.md)** (approved 2026-12-26; built in the launcher
> and `scripts/release_live.sh`): once it is installed on the Mac, a restart runs the released
> commit, not the newest `main`.

Status: Accepted as a **team convention**. GitHub does not enforce it: `main` has no branch protection.
Date: 2026-11-25 (team rule) · Source: PM rules of 2026-11-25; PR #5 (the service serves `origin/main`)

## Context

Until ADR-0030 is installed, the live service serves `origin/main` on every start
(`scripts/run_live.sh`, PR #5): whatever lands on `main` trades at the next restart, or after
a crash or reboot. Once it is installed, the service runs the commit in its release record,
and a merge alone changes nothing live. The rule below still matters: `main` is what gets
released.

Some changes went straight to `main` with no PR. The last one was on 2026-12-01.
Examples:

- 1285647, tokenless LAN;
- c1d121a, SAFE_MODE removed;
- 6a9cb1e, SPY held to expiry;
- 36bbb57, Options builder removed;
- a03d7e7, console restyle.

The user confirmed that some of these were their own deliberate changes. They got no
independent review before deploy.

## Decision

- Every change reaches `main` through a PR from a feature branch:
  - engineering sessions open the PR;
  - review comes from VERSION CONTROL, with CODE REVIEWER where needed;
  - **VERSION CONTROL merges with the user's approval**.
- Sessions never push to `main` and never run `gh pr merge` themselves.
- Work happens in a git worktree with a private `.env` copy and a scratch DB, never the
  real `backend/.env` or `trading.db`.
- Each branch starts from **`origin/main`, never local `main`**. The main checkout's
  local `main` is stale:
  `git fetch origin && git worktree add -b <branch> <path> origin/main`.
  No backend preview runs from the main checkout. (Team rule, PM, 2026-12-03.)
- A merged change goes live only when SYSTEM MAINTAINENCE releases it
  (`scripts/release_live.sh release <commit>`, ADR-0030), with the user's approval for that
  commit, outside the protected window: **from 09:30 ET until the session close + 65
  minutes**. The close comes from the shared calendar (ADR-0027); the release command
  reads it from the released code's calendar module and the clock, never from the app,
  and uses the strict 17:05 rule if it can't.
  - On a normal day that is 09:30–17:05 ET; on a 13:00 half day, 09:30–14:05 ET.
  - The user chose this rule on 2026-12-24 ("Close + 65 min").
  - On a weekend or exchange holiday there is no protected window.
  - To check it by hand, read `GET /api/market/status`, which is on the monitor list:
    `is_trading_day`, and `regular_close_et`, the day's close ("13:00" on a half day).
  - A rollback inside the window needs `rollback --to <commit> --closed-window` and the user's OK for
    that rollback. A rollback isn't started from 09:40 ET, so it can't run into 09:45–09:50,
    and the release command starts nothing from 09:15, so no restart runs into the open.
  - The window was widened from 16:00 on 2026-12-04 for the XSP settlement read and the
    backtest publish. The half-day form was added on 2026-12-24.
  - The reason: XSP reads its settlement value from the live stream until about close +
    61 min, and the QQQ backtest publishes at close + 60 min.
  - The XSP backtest publishes at close + 75 min from the separate refresh agent. It reads
    bars from the app, and if a restart interrupts it, it retries every 30 minutes.

## Consequences

- A direct push is still technically possible. When one appears, report it to the user
  through the PM, and don't treat it as unauthorized. The user may have made it on
  purpose.
- Optional, and the user's decision: turn on GitHub branch protection for `main`
  (require a PR, block force-push) to make this convention a rule.

## Where

- `scripts/run_live.sh`: runs the released commit (ADR-0030);
- `scripts/release_live.sh`: status, release and rollback;
- `docs/architecture/ownership.md`: who may change what.
