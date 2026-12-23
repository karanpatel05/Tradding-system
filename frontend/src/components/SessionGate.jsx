// The app's login gate (ADR-0023). On load it asks GET /api/session; when a password is
// required and there's no session it shows the login screen instead of the app. Any 401
// from an API call, or a socket closed with 4401, brings the login screen back (an
// expired session). Paper with no password set runs open, with a dismissible banner.
import { createContext, useCallback, useContext, useEffect, useState } from "react";
import { api } from "../api.js";
import { loginErrorText, logoutWithRetry, NO_PASSWORD_TEXT, needsLogin, onUnauthorized, sessionStateOf } from "../session.js";

const SessionContext = createContext({ required: false, logout: null });
export const useAppSession = () => useContext(SessionContext);

const BANNER_KEY = "ts_no_password_banner_dismissed";
const readDismissed = () => {
  try {
    return sessionStorage.getItem(BANNER_KEY) === "1";
  } catch {
    return false;
  }
};

export default function SessionGate({ children }) {
  const [state, setState] = useState(null); // null while loading
  const [originRefused, setOriginRefused] = useState(false);
  const [unreachable, setUnreachable] = useState(false);

  const load = useCallback(() => {
    setUnreachable(false);
    api
      .session()
      .then((d) => setState(sessionStateOf(d)))
      .catch((e) => {
        // An older server without the route: no login, as before. A 401: log in.
        // Anything else (the server down): say so, rather than ask for a password.
        if (e?.status === 404) setState(sessionStateOf(null));
        else if (e?.status === 401) setState({ authenticated: false, required: true, passwordSet: true });
        else setUnreachable(true);
      });
  }, []);

  useEffect(() => {
    load();
    return onUnauthorized((reason) => {
      if (reason === "origin") setOriginRefused(true);
      else setState((s) => (s ? { ...s, authenticated: false, required: true } : s));
    });
  }, [load]);

  const [logoutFailed, setLogoutFailed] = useState(false);
  const logout = useCallback(async () => {
    setLogoutFailed(false);
    if (await logoutWithRetry(() => api.logout())) {
      // A fresh page drops every socket and cached figure from the old session.
      window.location.reload();
    } else {
      // The session may still be valid: don't show the login screen as if it ended.
      setLogoutFailed(true);
    }
  }, []);

  if (state == null) {
    return (
      <div className="login-wrap" role="status">
        {unreachable ? (
          <div className="card login-card">
            <p>The server isn't answering.</p>
            <button className="btn" onClick={load}>Try again</button>
          </div>
        ) : "Loading…"}
      </div>
    );
  }
  if (needsLogin(state)) return <LoginScreen originRefused={originRefused} noPassword={state.passwordSet === false} />;
  return (
    <SessionContext.Provider value={{ required: state.required, logout }}>
      {!state.required && state.passwordSet === false && <NoPasswordBanner />}
      {logoutFailed && (
        <p className="banner error" role="alert">Logout didn't finish; try again.</p>
      )}
      {originRefused && (
        <p className="banner error login-origin" role="alert">
          The server refused this address (origin check). Open the app from its usual address.
        </p>
      )}
      {children}
    </SessionContext.Provider>
  );
}

function LoginScreen({ originRefused, noPassword }) {
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  const submit = async (e) => {
    e.preventDefault();
    if (!password || busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.login(password);
      // Don't keep the password in memory while the page reloads.
      setPassword("");
      window.location.reload();
    } catch (err) {
      setError(loginErrorText(err));
      setBusy(false);
    }
  };

  return (
    <div className="login-wrap">
      <form className="card login-card" onSubmit={submit} aria-label="Log in">
        <h1>Trading System</h1>
        {noPassword ? (
          // Live mode with no password set: login is required but impossible (409).
          <p className="banner warn" role="alert">{NO_PASSWORD_TEXT}</p>
        ) : (
          <p className="muted small">Enter the app password to continue.</p>
        )}
        <label htmlFor="login-password">Password</label>
        <input
          id="login-password"
          className="input"
          type="password"
          autoComplete="current-password"
          autoFocus
          value={password}
          onChange={(e) => setPassword(e.target.value)}
        />
        {(error || originRefused) && (
          <p className="banner error" role="alert">
            {error || loginErrorText({ status: 403 })}
          </p>
        )}
        <button className="btn primary" type="submit" disabled={busy || !password || noPassword}>
          {busy ? "Logging in…" : "Log in"}
        </button>
      </form>
    </div>
  );
}

function NoPasswordBanner() {
  const [dismissed, setDismissed] = useState(readDismissed);
  if (dismissed) return null;
  return (
    <p className="banner warn no-password-banner" role="status">
      No app password is set, so anyone who can reach this address can use the app. Set one
      before switching to live mode.
      <button
        className="btn ghost tiny"
        onClick={() => {
          try {
            sessionStorage.setItem(BANNER_KEY, "1");
          } catch {
            // Storage can be unavailable; dismissing still hides it until reload.
          }
          setDismissed(true);
        }}
      >
        Dismiss
      </button>
    </p>
  );
}

// Toolbar logout, shown only when the app requires a login.
export function LogoutButton() {
  const { required, logout } = useAppSession();
  if (!required || !logout) return null;
  return (
    <button className="btn ghost" onClick={logout}>
      Log out
    </button>
  );
}
