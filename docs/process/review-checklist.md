# Trading-safety review checklist

Use this list on every PR before approving it. Each item comes from something that went wrong in this repo, and the incident is linked so you can see what "wrong" looked like. Code references give the file and function, not line numbers.

A review replies **APPROVE**, or gives numbered findings. Each finding has:
- a severity (blocker, major or minor);
- `file:function` (or `file:line`);
- a concrete failure scenario: the inputs or state, and the wrong order, booking or write that results.

Check what the PR claims yourself. Don't take the description's word for it.

## 0. How to run a review (never touch the real `.env` or DB)

1. Check out the PR head in a throwaway git worktree, not in the main checkout:
   `git worktree add ../_review-<pr> <pr-head>`.
2. Give the worktree its own `backend/.env`:
   - copy it, or use none at all;
   - **never symlink it to the real `.env`.**
   `tests/__init__.py` refuses to run when `.env` is a symlink or is the main checkout's own file (#16).
3. Run the backend suite against a scratch DB:
   `cd backend && DATABASE_URL=sqlite+aiosqlite:///./_t_review.db python -m pytest -q`.
   - The guard refuses an empty URL and any URL that points at `trading.db` or `trading-live.db` (any letter case, or through a link).
   - Report the pass and fail counts. Don't summarize them as "tests pass".
4. Build the frontend: `npm --prefix frontend ci && npm --prefix frontend run build`.
   - `package.json` has no test script today. If a PR adds one, run it too.
   - Don't report frontend tests that don't exist.
5. Don't start the app against real data:
   - no `preview_start "backend"`, no restarts, no live API writes;
   - if you need to see it run, use `--lifespan off` and a copy of the DB **under another
     name**: a process that isn't the live service refuses any file called `trading.db` or
     `trading-live.db` (ADR-0029).
6. Remove the worktree when you're done.

## 1. Quotes: stub, stale and one-sided (#17)

On 2026-11-25 an XSP short-call stop fired 3 s after entry, on a quote of **bid 4.52 / ask 9.99**. The stop was 7.875 and the mid was 7.26. The close was priced at 10.05; paper filled at 5.48.

- [ ] Every new trigger built on a quote (stop, take-profit, alert, broker-stop pause) goes through the same rules as `iron_fly/logic.py:stop_check`:
  - the quote is fresh (≤ 5 s) and two-sided (bid > 0);
  - the ask is used only when the spread is sane, otherwise the mid;
  - a trigger is confirmed on a later check before acting.
- [ ] Close limits are capped the way `stop_close_limit` caps them: never just "ask + x" on a wide quote.
- [ ] No quote is not the same as a zero bid (`ac4a2cb`). A `None` quote retries or fails; it never reads as "worthless, let it settle".
- [ ] A new feed or provider path can't return stale or one-sided data that looks fresh.
- [ ] Tests feed the recorded stub quote and check that it does **not** fire.

## 2. Kill switch never leaves a naked short (`ac4a2cb`, `50b52d6`, after #14)

`flatten_all` once sold the long index wings while a short stayed open. The short had been skipped before closing, because of a resting app order or an account mismatch, so the gate never saw it.

- [ ] In `broker/orders.py:flatten_all`, cash-settled index **longs are held unless every index short was attempted and fully closed**.
- [ ] A short whose close was capped by a lagging account read (account shows fewer contracts than the app holds) still counts as **open**.
- [ ] Any change to the kill switch or flatten keeps this order: cancel resting orders (broker stops included, #43), confirm the cancel within a time bound, close the shorts, and only then the longs.
- [ ] `/api/kill` with Alpaca unconfigured leaves transmitted legs open. It doesn't mark them closed.
- [ ] Tests cover a skipped short, a lagging account read and a missing quote. Each one holds the longs.

## 3. No double orders, no double closes (#22 lock)

The 5-minute monitor or a starting worker could run between the kill switch's cancel and its close. It saw "no exit working" and sent a second close, over-closing into an opposite position. The fix serialized the kill switch with the automatic share exit (a shared lock). The lesson stands for any automatic exit: one closer at a time, with the kill switch serialized against it. (The SPY delivered-share code was removed in ADR-0013.)

- [ ] Every **new close path** is serialized with `flatten_all` and with every other closer of the same position. That includes broker stops (#43), stop take-over, pre-close flatten, QQQ exits and restart recovery.
  - Name the lock, or explain why no lock is needed.
  - Don't assume one exists for XSP or QQQ. Find it.
- [ ] An order in an **unknown state** (a timeout, a 5xx, `submitting`) is **never resent**. Only a definite refusal (a 4xx or the paper lock) is marked `rejected` and may be retried, and retries are capped.
- [ ] Before sending, re-read whether an exit is already working. Use broker and ledger state, not a flag kept in memory.
- [ ] Every order carries the `tsys-` tag and an app intent, so the ledger can attribute it.
- [ ] Tests run the two closers concurrently, in both orders, with a slowed POST. Exactly one close goes out, and two go out with the lock disabled.

## 4. Expiry and settlement booking (#34)

QQQ sessions went **ambiguous** because Alpaca's fill activity says `side: "sell_short"` while the mleg order leg it fills says `side: "sell"`. The comparison was literal.

- [ ] Any code that matches broker activity to order legs normalizes Alpaca's vocabulary. See `iron_fly/expiry_evidence.py:_check_fills`.
- [ ] Test fixtures use what the broker really sends (`sell_short`, `OPEXP`, `OPASN`, `OPEXC`), not what the code expects. A fixture written to match the code proves nothing.
- [ ] Cash-settled XSP books settlement at intrinsic, never share delivery. SPY was removed (ADR-0013); only the read-only legacy expiry reader (`broker/legacy_spy.py`, legs and shares) stays, and the ledger must keep calling it.
- [ ] Booking is idempotent: re-running the expiry monitor or restarting never books twice.
- [ ] Ambiguous evidence holds and alerts once. It never guesses a P&L.

## 5. One trader per DB; preview safety (#42)

On Dec 3 a Claude-app preview of the tracked `.claude/launch.json` "backend" config ran from the main checkout against the real `backend/.env` and `trading.db`. It ran the QQQ worker, placed its own QQQ order on the shared paper account, wrote duplicate trade records and overwrote the session row.

- [ ] Once #42 lands, the single-trader lock (`flock` on `<db>.trader.lock`) still guards every path that writes: startup recovery, workers, expiry monitors, the fund snapshot and every order function. A second backend runs in **observer mode**: no orders, and non-GET requests return 503.
- [ ] New background tasks, schedulers or startup hooks check that lock. They must not start before it is taken.
- [ ] No PR adds a launch or preview config, script or doc that runs the backend on the real `.env` or DB.
- [ ] Until #42 lands, the "backend" entry in `.claude/launch.json` still runs on the real `.env` and DB. Flag any PR that leans on it.

## 6. Tests never touch the real `.env` or DB (#16, 2026-07-15)

- **2026-11-24:** routing was found **off** after a restart. A test had flipped it through `PUT /api/system/live-orders` and rewrote the real `backend/.env` through a symlinked worktree file.
- **2026-07-15:** fixture rows landed in `trading.db` and force-closed a live paper position.

- [ ] New code that writes settings goes through `_ENV_PATH` in `auth/routes.py` and `routers/system.py`, which the autouse fixture in `tests/conftest.py` redirects. A new writer needs the same redirect.
- [ ] Nothing weakens `tests/__init__.py` or `tests/_env_guard.py`: not the DATABASE_URL refusal, the symlink or main-checkout check, credential blanking, or `ENABLE_LIVE_ORDERS=false`.
- [ ] Tests that opt in to routing or credentials do it with `monkeypatch`, not by changing the environment for the whole process.
- [ ] No test or script opens a hard-coded DB path.

## 7. Paper lock and routing gate

- [ ] Every Alpaca write goes through `broker/alpaca_client.py:trading_base()` and `is_paper_url`, which allow exactly `https://paper-api.alpaca.markets`. No direct `httpx` call to a trading host.
- [ ] Routing still refuses when the paper keys are missing (#16). `ENABLE_LIVE_ORDERS=false` still means simulated fills, and paths that must never be simulated refuse outright.
- [ ] Nothing adds a live-money path to the app. **The real-money daemon `com.karan.spreadlive` is out of scope: no PR touches it, its plist or its config.**
- [ ] XSP's app stop close rests at the **fresh mid, never a market order** (ADR-0011 final rule, #103), after cancel-confirming the broker stop. Kill switch, daily-loss and pre-close flattens stay **immediate and marketable**.

## 8. Sizing and allocation

- [ ] Order quantity comes from the 09:30 fund-allocation snapshot (XSP/QQQ 50/50). It is bounded above by the strategy's share of the fund and below by 0. Zero means don't trade; it is never rounded up to 1.
- [ ] A missing or stale snapshot fails closed: no entry. It never falls back to the full account equity.
- [ ] Changing the allocation in the middle of the day doesn't resize or re-enter an open position.
- [ ] Prices go out on the instrument's tick (XSP: $0.01 below $3.00, $0.05 from $3.00 up), rounded in the safe direction. Off-tick prices are refused before they are sent (#43).

## 9. Restart recovery

- [ ] After a restart, open positions, resting orders and broker stops are re-adopted from broker plus ledger state. They are not re-entered or re-closed.
- [ ] A broker stop swept while the app was down is detected, and a missing one is placed (#43). No position is left unprotected and none is double-protected.
- [ ] Work after a restart is idempotent: it never re-sends an entry or a close whose state was `submitting`.

## 10. Hygiene

- [ ] No secrets, tokens, account numbers or keys in code, tests, fixtures, docs or the PR body.
- [ ] No absolute user paths (`/Users/...`) in new tracked files.
- [ ] No real broker order IDs or account data beyond what an incident write-up needs.

## Not bugs: the user's deliberate choices

Don't flag these:
- tokenless LAN access (app-token removal `1285647`);
- SAFE_MODE removal;
- SPY removed from the app (ADR-0013; past days stay visible in the journal and calendar);
- QQQ trading in-app on Alpaca paper, while the separate daemon routes real orders to Alpaca live;
- `ENABLE_LIVE_ORDERS` defaulting to on (still paper-only, #16).
