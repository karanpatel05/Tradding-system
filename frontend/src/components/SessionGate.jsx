// The app's login gate (ADR-0023). On load it asks GET /api/session; when a password is
// required and there's no session it shows the login screen instead of the app. Any 401
// from an API call, or a socket closed with 4401, brings the login screen back (an
// expired session). Paper with no password set runs open, with a dismissible banner.
import { createContext, useCallback, useContext, useEffect, useState } from "react";
import { api } from "../api.js";
import { HOME } from "../route.js";
import { logoutWithRetry, needsLogin, onUnauthorized, sessionStateOf } from "../session.js";
import Contain from "./Contain.jsx";
import LoginScreen, { LoginNotice, LogoutUnfinished, Waiting } from "./LoginScreen.jsx";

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
      // replace, not assign: Back must not lead to the page with the account on it.
      window.location.replace(HOME);
    } else {
      // Hide the app here, but don't imply the session ended on the server: it may not have.
      setLogoutFailed(true);
    }
  }, []);

  if (state == null) {
    if (!unreachable) return <Waiting />;
    return (
      <LoginNotice title="Can't reach the app" action="Try again" onAction={load} hollow>
        <p className="login-lead">The server isn't answering, so you can't log in yet.</p>
      </LoginNotice>
    );
  }
  if (logoutFailed) return <LogoutUnfinished onRetry={logout} />;
  if (needsLogin(state)) return <LoginScreen originRefused={originRefused} noPassword={state.passwordSet === false} />;
  return (
    <SessionContext.Provider value={{ required: state.required, logout }}>
      {!state.required && state.passwordSet === false && <Contain name="The no-password banner"><NoPasswordBanner /></Contain>}
      {originRefused && (
        <p className="banner error login-origin" role="alert">
          The server refused this address (origin check). Open the app from its usual address.
        </p>
      )}
      {children}
    </SessionContext.Provider>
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
