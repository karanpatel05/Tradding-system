import assert from "node:assert/strict";
import test from "node:test";

import { loginErrorText, loginWait, needsLogin, onUnauthorized, sessionCloseReason, sessionStateOf, signalUnauthorized, WS_BAD_ORIGIN, WS_NO_SESSION } from "./session.js";

test("the session state decides the login screen and the no-password banner", () => {
  // Password set, not logged in: login screen.
  const out = sessionStateOf({ authenticated: false, required: true, password_set: true });
  assert.equal(needsLogin(out), true);
  // Logged in: the app.
  assert.equal(needsLogin(sessionStateOf({ authenticated: true, required: true, password_set: true })), false);
  // Paper with no password: open, banner case.
  const open = sessionStateOf({ authenticated: false, required: false, password_set: false });
  assert.equal(needsLogin(open), false);
  assert.equal(open.passwordSet, false);
  // Live with no password set: login required, but the form explains why it can't work.
  const locked = sessionStateOf({ authenticated: false, required: true, password_set: false });
  assert.equal(needsLogin(locked), true);
  assert.equal(locked.passwordSet, false);
  // An older server (no /api/session): open, no banner.
  assert.deepEqual(sessionStateOf(null), { authenticated: true, required: false, passwordSet: null });
});

test("login errors: wrong password, rate limit with Retry-After, origin, other", () => {
  assert.equal(loginErrorText({ status: 401 }), "Wrong password. Try again.");
  assert.equal(loginErrorText({ status: 429, retryAfter: 4.2 }), "Too many tries. Try again in 5 seconds.");
  assert.equal(loginErrorText({ status: 429, retryAfter: NaN }), "Too many tries. Try again shortly.");
  assert.match(loginErrorText({ status: 403 }), /origin/);
  assert.match(loginErrorText({ status: 409 }), /set_password/);
  assert.equal(loginErrorText({ status: 500, message: "Server error" }), "Server error");
  assert.match(loginErrorText(new TypeError("Failed to fetch")), /^Can't reach the app/);
  assert.equal(loginErrorText(null), null);
  assert.equal(loginWait({ status: 429, retryAfter: 0.4 }), 1);
  assert.equal(loginErrorText({ status: 429, retryAfter: 0.4 }), "Too many tries. Try again in 1 second.");
  assert.equal(loginWait({ status: 429, retryAfter: 99999 }), 60, "a wrong header can't lock the form");
  assert.equal(loginWait({ status: 401, retryAfter: 5 }), null);
});

test("socket close codes 4401/4403 mean login/origin; others reconnect", () => {
  assert.equal(sessionCloseReason(WS_NO_SESSION), "session");
  assert.equal(sessionCloseReason(WS_BAD_ORIGIN), "origin");
  assert.equal(sessionCloseReason(1006), null);
  assert.equal(sessionCloseReason(undefined), null);
});

test("unauthorized signals reach every listener until they unsubscribe", () => {
  const seen = [];
  const off = onUnauthorized((r) => seen.push(r));
  signalUnauthorized("session");
  signalUnauthorized("origin");
  off();
  signalUnauthorized("session");
  assert.deepEqual(seen, ["session", "origin"]);
});

test("logout retries on 503 with Retry-After, treats 401 as done, reports failure", async () => {
  const { logoutWithRetry } = await import("./session.js");
  const waits = [];
  const sleep = async (ms) => { waits.push(ms); };
  const fails = (n, status, retryAfter) => {
    let left = n;
    return async () => { if (left-- > 0) throw Object.assign(new Error("x"), { status, retryAfter }); };
  };
  assert.equal(await logoutWithRetry(fails(0), { sleep }), true);
  assert.equal(await logoutWithRetry(fails(2, 503, 1), { sleep }), true);
  assert.deepEqual(waits, [1000, 1000]);
  assert.equal(await logoutWithRetry(fails(5, 503, 2), { sleep }), false);
  assert.equal(await logoutWithRetry(fails(1, 401), { sleep }), true);
  assert.equal(await logoutWithRetry(fails(1, 500), { sleep }), false);
});

test("logout waits: Retry-After capped at 5 s; 1 s when missing or 0", async () => {
  const { logoutWithRetry } = await import("./session.js");
  const run = async (retryAfter) => {
    const waits = [];
    let left = 1;
    await logoutWithRetry(async () => { if (left-- > 0) throw Object.assign(new Error("busy"), { status: 503, retryAfter }); },
      { sleep: async (ms) => { waits.push(ms); } });
    return waits;
  };
  assert.deepEqual(await run(30), [5000]);
  assert.deepEqual(await run(undefined), [1000]);
  assert.deepEqual(await run(0), [1000]);
  assert.deepEqual(await run(NaN), [1000]);
  assert.deepEqual(await run(3), [3000]);
});
