// App login (ADR-0023): a session cookie (HttpOnly, SameSite=Strict) the page never
// reads. Any protected call or socket refused for a missing or expired session raises
// "unauthorized", and the SessionGate shows the login screen. Pure helpers, no React.

const listeners = new Set();

export function onUnauthorized(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function signalUnauthorized(reason = "session") {
  for (const fn of listeners) fn(reason);
}

// WebSocket close codes the server uses for login (ADR-0023): 4401 no session, 4403 a
// refused Origin. Either way the socket must not retry.
export const WS_NO_SESSION = 4401;
export const WS_BAD_ORIGIN = 4403;

export function sessionCloseReason(code) {
  if (code === WS_NO_SESSION) return "session";
  if (code === WS_BAD_ORIGIN) return "origin";
  return null;
}

// The session state from GET /api/session ({authenticated, required, password_set}).
// An older server without the route behaves as before: no login, no banner.
export function sessionStateOf(data) {
  if (!data || typeof data !== "object") return { authenticated: true, required: false, passwordSet: null };
  return {
    authenticated: data.authenticated === true,
    required: data.required === true,
    passwordSet: typeof data.password_set === "boolean" ? data.password_set : null,
  };
}

// Show the login screen?
export const needsLogin = (state) => Boolean(state?.required && !state.authenticated);

// The message for a failed login: a wrong password, a rate limit (with the server's
// Retry-After seconds), or anything else.
export const NO_PASSWORD_TEXT = "No app password is set. Set one on the Mac with backend/scripts/set_password.py, then reload.";

export function loginErrorText(err) {
  if (!err) return null;
  if (err.status === 401) return "Wrong password";
  if (err.status === 429) {
    const s = Number(err.retryAfter);
    return Number.isFinite(s) && s > 0
      ? `Too many attempts. Try again in ${Math.ceil(s)} s.`
      : "Too many attempts. Try again shortly.";
  }
  if (err.status === 409) return NO_PASSWORD_TEXT;
  if (err.status === 403) return "This address isn't allowed to log in (origin check).";
  return err.message || "Login failed";
}

// Log out, retrying while the server answers 503 (its session store is briefly busy; it
// keeps the cookie so a retry can finish). A 401 means the session is already gone.
// Returns true when the session is gone; false when the logout didn't finish.
export async function logoutWithRetry(call, { tries = 3, sleep = (ms) => new Promise((r) => setTimeout(r, ms)) } = {}) {
  for (let attempt = 1; attempt <= tries; attempt++) {
    try {
      await call();
      return true;
    } catch (err) {
      if (err?.status === 401) return true;
      if (err?.status !== 503 || attempt === tries) return false;
      const wait = Number(err.retryAfter);
      await sleep(Math.min(Number.isFinite(wait) && wait > 0 ? wait : 1, 5) * 1000);
    }
  }
  return false;
}
