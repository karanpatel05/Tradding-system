// The app's login gate (ADR-0023). On load it asks GET /api/session; when a password is
// required and there's no session it shows the login screen instead of the app. Any 401
// from an API call, or a socket closed with 4401, brings the login screen back (an
// expired session). Paper with no password set runs open, with a dismissible banner.
import { createContext, useCallback, useContext, useEffect, useState } from "react";
import { api } from "../api.js";
import { loginErrorText, logoutWithRetry, NO_PASSWORD_TEXT, needsLogin, onUnauthorized, sessionStateOf } from "../session.js";
import BrandLogo from "./BrandLogo.jsx";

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
    // No reset here: a retry from the logged-out screen must not flash the app back.
    if (await logoutWithRetry(() => api.logout())) {
      // A fresh page drops every socket and cached figure from the old session.
      window.location.reload();
    } else {
      // Hide the app here, but don't imply the session ended on the server: it may not have.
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
  if (logoutFailed) return <LogoutUnfinished onRetry={logout} />;
  if (needsLogin(state)) return <LoginScreen originRefused={originRefused} noPassword={state.passwordSet === false} />;
  return (
    <SessionContext.Provider value={{ required: state.required, logout }}>
      {!state.required && state.passwordSet === false && <NoPasswordBanner />}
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
        <h1><BrandLogo /></h1>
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

// Shown when a logout didn't go through: the app is hidden on this screen, but the
// session may still be valid on the server, so say so and offer to try again.
function LogoutUnfinished({ onRetry }) {
  const [busy, setBusy] = useState(false);
  return (
    <div className="login-wrap">
      <div className="card login-card" role="alert" aria-label="Logout didn't finish">
        <h1><BrandLogo /></h1>
        <p>Logout didn't finish — try again.</p>
        <p className="muted small">
          The app is hidden on this screen, but your session may still be active on the server until a
          logout goes through.
        </p>
        <button
          className="btn primary"
          disabled={busy}
          onClick={async () => {
            setBusy(true);
            await onRetry();
            setBusy(false);
          }}
        >
          {busy ? "Logging out…" : "Try logging out again"}
        </button>
      </div>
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
