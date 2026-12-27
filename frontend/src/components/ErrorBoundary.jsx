// What the dashboard shows when part of it can't be drawn (Contain.jsx catches the error).
// Emergency stop stays on screen in every case.
import ErrorBoundary from "./Contain.jsx";
import KillSwitch from "./KillSwitch.jsx";

export default ErrorBoundary;

const detail = (error) => String(error?.message || error).slice(0, 200);
const reload = () => window.location.reload();

// One tab. Give it `key={tab}`, so opening another tab starts clean.
export function TabBoundary({ name, children }) {
  return (
    <ErrorBoundary name={name} fallback={({ error, retry }) => (
      <section className="card crash" role="alert">
        <h2>{name} stopped working</h2>
        <p>
          This is a display problem on this page only. Emergency stop and the other pages still work, and your strategies
          run on the server, so this doesn't stop them.
        </p>
        <p className="muted small">{detail(error)}</p>
        <div className="crash-actions">
          <button className="btn primary" type="button" onClick={retry}>Try again</button>
          <button className="btn ghost" type="button" onClick={reload}>Reload the app</button>
        </div>
      </section>
    )}>{children}</ErrorBoundary>
  );
}

// A small part around the tabs. What it would have said is lost, so it says that much.
export function PartBoundary({ name, children }) {
  return (
    <ErrorBoundary name={name} fallback={({ retry }) => (
      <span className="crash-part" role="status">
        {name} can't be shown. <button className="btn ghost tiny" type="button" onClick={retry}>Try again</button>
      </span>
    )}>{children}</ErrorBoundary>
  );
}

// Emergency stop itself. If its result can't be drawn, the stop may still have gone
// through, so never suggest that nothing happened.
export function KillBoundary({ children }) {
  return (
    <ErrorBoundary name="Emergency stop" fallback={({ retry }) => (
      <div className="banner error" role="alert">
        Emergency stop hit a display problem. If you just used it, it may have gone through: check your positions at Alpaca.{" "}
        <button className="btn danger" type="button" onClick={retry}>Show Emergency stop again</button>
      </div>
    )}>{children}</ErrorBoundary>
  );
}

// The last resort, when the frame around the tabs breaks: Emergency stop and a reload.
export function AppBoundary({ children }) {
  return (
    <ErrorBoundary name="The dashboard" fallback={({ error }) => (
      <main className="crash-app">
        <section className="card crash" role="alert">
          <h1>The dashboard stopped working</h1>
          <KillBoundary><KillSwitch /></KillBoundary>
          <p>
            This is a display problem. Your strategies run on the server, so this doesn't stop them. Emergency stop still
            works here.
          </p>
          <p className="muted small">{detail(error)}</p>
          <div className="crash-actions">
            <button className="btn primary" type="button" onClick={reload}>Reload the app</button>
          </div>
        </section>
      </main>
    )}>{children}</ErrorBoundary>
  );
}
