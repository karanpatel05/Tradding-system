// What the dashboard shows when part of it can't be drawn (Contain.jsx catches the error).
import ErrorBoundary from "./Contain.jsx";
import PauseAll from "./PauseAll.jsx";
import { CLOSE_AT_ALPACA } from "./strategySwitch.js";

export default ErrorBoundary;

const detail = (error) => String(error?.message || error).slice(0, 200);
const reload = () => window.location.reload();

// One tab. Give it `key={tab}`, so opening another tab starts clean. `pause`: the Strategies
// page, whose cards hold every Pause button, so its error screen has one for all of them.
export function TabBoundary({ name, pause = false, children }) {
  return (
    <ErrorBoundary name={name} fallback={({ error, retry }) => (
      <section className="card crash" role="alert">
        <h2>{name} stopped working</h2>
        <p>
          This is a display problem on this page only. The other pages still work, and your strategies run on the server,
          so this doesn't stop them.{!pause && ` ${CLOSE_AT_ALPACA}`}
        </p>
        <p className="muted small">{detail(error)}</p>
        <div className="crash-actions">
          <button className="btn primary" type="button" onClick={retry}>Try again</button>
          <button className="btn ghost" type="button" onClick={reload}>Reload the app</button>
        </div>
        {pause && <PartBoundary name="Pausing all strategies"><PauseAll /></PartBoundary>}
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

// The last resort, when the frame around the tabs breaks: a reload, and a way to
// stop new trades, since no strategy's card can be reached.
export function AppBoundary({ children }) {
  return (
    <ErrorBoundary name="The dashboard" fallback={({ error }) => (
      <main className="crash-app">
        <section className="card crash" role="alert">
          <h1>The dashboard stopped working</h1>
          <p>
            This is a display problem. Your strategies run on the server, so this doesn't stop them.
          </p>
          <p className="muted small">{detail(error)}</p>
          <div className="crash-actions">
            <button className="btn primary" type="button" onClick={reload}>Reload the app</button>
          </div>
          <PartBoundary name="Pausing all strategies"><PauseAll /></PartBoundary>
        </section>
      </main>
    )}>{children}</ErrorBoundary>
  );
}
