// Downloads the dashboard once SessionGate lets it render, so nothing of it is fetched on
// the login screen.
import { useEffect, useState } from "react";
import { LoginNotice, Waiting } from "./LoginScreen.jsx";

const SLOW_MS = 20_000;

export default function LoadOperator({ load = () => import("../Operator.jsx") }) {
  const [state, setState] = useState({ App: null, failed: false });
  useEffect(() => {
    let alive = true;
    // A download that hangs gets the same message. If it does finish, the dashboard opens.
    const slow = setTimeout(() => setState((s) => (s.App ? s : { App: null, failed: true })), SLOW_MS);
    load().then(
      (m) => alive && setState({ App: m.default, failed: false }),
      // Usually a page opened just before an update: its files are gone from the server.
      () => alive && setState({ App: null, failed: true }),
    );
    return () => {
      alive = false;
      clearTimeout(slow);
    };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps -- once per page
  if (state.failed) {
    return (
      <LoginNotice title="The dashboard didn't load" action="Reload" onAction={() => window.location.reload()}>
        <p className="login-lead">The app may have just been updated or restarted. Reload to try again.</p>
      </LoginNotice>
    );
  }
  return state.App ? <state.App /> : <Waiting />;
}
