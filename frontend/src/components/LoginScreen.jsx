// The login screen (ADR-0023) and the other full-page messages shown without the app. It
// knows New York's time and nothing else: no account, no market state. Its styles stand
// alone (login.css), because the dashboard's aren't loaded yet.
import { useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { HOME } from "../route.js";
import { MARKS, newYorkTime, placeOnLine } from "../nyClock.js";
import { loginErrorText, loginWait, NO_PASSWORD_TEXT, waitText } from "../session.js";
import BrandLogo from "./BrandLogo.jsx";
import "./login.css";

function useNewYorkTime() {
  const [now, setNow] = useState(() => newYorkTime());
  useEffect(() => {
    const timer = setInterval(() => {
      const next = newYorkTime();
      setNow((old) => (old.minutes === next.minutes ? old : next));
    }, 1000);
    return () => clearInterval(timer);
  }, []);
  return now;
}

function Frame({ hollow = false, children }) {
  const { time, period, minutes } = useNewYorkTime();
  const here = placeOnLine(minutes) + "%";
  return (
    <div className="login">
      <header><a href={HOME} aria-label="KESHA Capitals, home"><BrandLogo /></a></header>
      <main>
        <div className="login-clock">
          <p className="login-time">{time}<span>{" "}{period}</span></p>
          <p className="login-city">New York</p>
        </div>
        <div className="login-panel">{children}</div>
      </main>
      <div className={"login-line" + (hollow ? " hollow" : "")} style={{ "--here": here }} aria-hidden="true">
        {MARKS.map((m) => (
          <span key={m.label} className={m.wide ? "wide" : undefined} style={{ left: placeOnLine(m.minutes) + "%" }}>{m.label}</span>
        ))}
        <i />
      </div>
    </div>
  );
}

// Before the server has answered, or while the dashboard downloads.
export function Waiting() {
  return <div className="login login-waiting" role="status">Loading…</div>;
}

// A message with one button: the app can't be reached, a logout that didn't finish.
export function LoginNotice({ title, action, onAction, busy = false, hollow = false, children }) {
  return (
    <Frame hollow={hollow}>
      <div className="login-form" role="alert">
        <h1>{title}</h1>
        {children}
      </div>
      <button className="login-button" type="button" disabled={busy} onClick={onAction}>{action}</button>
    </Frame>
  );
}

// Seconds left of a wait that ends at `until`, counted down on screen. performance.now()
// only runs forward, so changing the computer's clock can't stretch the wait.
function useSecondsLeft(until) {
  const [, tick] = useState(0);
  const left = until ? Math.max(0, Math.ceil((until - performance.now()) / 1000)) : 0;
  useEffect(() => {
    if (!left) return undefined;
    const timer = setTimeout(() => tick((n) => n + 1), 250);
    return () => clearTimeout(timer);
  });
  return left;
}

export default function LoginScreen({ originRefused, noPassword }) {
  const [password, setPassword] = useState("");
  const [shown, setShown] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState(null); // { text } or { until, seconds }
  const input = useRef(null);
  const left = useSecondsLeft(failure?.until);

  const submit = async (e) => {
    e.preventDefault();
    if (!password || busy || left || noPassword) return;
    setBusy(true);
    setFailure(null);
    try {
      await api.login(password);
      // Don't keep the password in memory while the page reloads.
      setPassword("");
      window.location.reload();
    } catch (err) {
      const seconds = loginWait(err);
      setFailure(seconds ? { seconds, until: performance.now() + seconds * 1000 } : { text: loginErrorText(err) });
      setBusy(false);
      input.current?.focus();
    }
  };

  const waited = failure?.until && !left;
  const text = failure?.text || (originRefused && !failure ? loginErrorText({ status: 403 }) : null);
  return (
    <Frame>
      <form className="login-form" onSubmit={submit} aria-label="Log in">
        <h1>Log in</h1>
        {noPassword ? (
          // Live mode with no password set: login is required but impossible (409).
          <p className="login-message wait" role="alert">{NO_PASSWORD_TEXT}</p>
        ) : (
          <p className="login-lead">Enter the app password.</p>
        )}
        <label htmlFor="login-password">Password</label>
        <div className={"login-field" + (text ? " bad" : "")}>
          <input
            id="login-password"
            ref={input}
            type={shown ? "text" : "password"}
            autoComplete="current-password"
            autoCapitalize="none"
            spellCheck="false"
            autoFocus
            aria-invalid={failure?.text ? true : undefined}
            aria-describedby="login-message"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
          <button type="button" aria-label={shown ? "Hide password" : "Show password"} onClick={() => setShown((v) => !v)}>
            {shown ? "Hide" : "Show"}
          </button>
        </div>
        <div id="login-message">
          {text && <p className="login-message" role="alert">{text}</p>}
          {left > 0 && (
            <p className="login-message wait">
              {/* Announced once; the number that counts down is only drawn. */}
              <span className="login-hidden" role="alert">{waitText(failure.seconds)}</span>
              <span aria-hidden="true">{waitText(left)}</span>
            </p>
          )}
          {waited && <p className="login-message plain" role="status">You can try again now.</p>}
        </div>
        <button className="login-button" type="submit" disabled={busy || left > 0 || !password || noPassword}>
          {busy ? "Logging in…" : "Log in"}
        </button>
      </form>
    </Frame>
  );
}

// A logout that didn't go through: the app is hidden on this screen, but the session may
// still be valid on the server, so say so and offer to try again.
export function LogoutUnfinished({ onRetry }) {
  const [busy, setBusy] = useState(false);
  const retry = async () => {
    setBusy(true);
    await onRetry();
    setBusy(false);
  };
  return (
    <LoginNotice title="Logout didn't finish" busy={busy} onAction={retry} action={busy ? "Logging out…" : "Try logging out again"}>
      <p className="login-lead">
        The app is hidden on this screen, but your session may still be active on the server until a logout goes through.
      </p>
    </LoginNotice>
  );
}
