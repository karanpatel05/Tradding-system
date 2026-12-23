// Positions: the strategies running now, and every position with its legs and today's
// P&L, under the account's Today / MTD / YTD. Rows show today only; month and year are
// account-level (the header).
import { useAccountFigures } from "../hooks/useAccountFigures.js";
import { PnlStats } from "./AccountSummary.jsx";
import { LiveUpdated, PositionCard } from "./LiveStrategyPositions.jsx";

const isRunning = (s) => Boolean(s.controls?.running ?? s.running);

export default function PositionsTab({ onOpenStrategy }) {
  const { directory, cards, live, today, periods } = useAccountFigures();
  const running = cards.filter(isRunning);
  // Strategies the app tracks holdings for (an external runner reports elsewhere).
  const tracked = cards.filter((s) => !s.external_runner);
  return (
    <div className="dashboard positions-page">
      <header className="page-head">
        <div>
          <h1>Positions</h1>
          <p className="page-description">What is running and what is open, with today's P&L.</p>
        </div>
        <LiveUpdated live={live} />
      </header>
      <div className="positions-periods" aria-label="Account P&L">
        <PnlStats today={today} periods={periods} />
      </div>
      <section className="card positions-running" aria-label="Strategies running">
        <div className="card-head">
          <h2>Strategies running</h2>
          <span className="count-pill">
            {directory.data ? `${running.length} of ${cards.length}` : "Loading…"}
          </span>
        </div>
        {directory.error && !directory.data ? (
          <p className="small muted">Could not load strategies: {directory.error}</p>
        ) : (
          <ul>
            {cards.map((s) => (
              <li key={s.key}>
                <button className="link-btn" onClick={() => onOpenStrategy?.(s.key)}>{s.name}</button>
                <span className="small muted">
                  {s.holdings?.open_legs != null && `${s.holdings.open_legs} open ${s.holdings.open_legs === 1 ? "leg" : "legs"} · `}
                  <span className={`pill ${isRunning(s) ? "live" : "idle"}`}>{isRunning(s) ? "Running" : "Not running"}</span>
                </span>
              </li>
            ))}
          </ul>
        )}
      </section>
      <section className="strat-live" aria-label="Positions by strategy">
        <div className="strat-live-head"><h2>Positions by strategy</h2></div>
        {tracked.length === 0 ? (
          <div className="card empty">{directory.data ? "No strategy holdings are tracked by this app." : "Loading…"}</div>
        ) : (
          <div className="strat-live-grid">
            {tracked.map((s) => (
              <PositionCard key={s.key} strategy={s}
                data={live.snapshot?.strategies?.[s.key]}
                loading={!live.snapshot && !live.error} />
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
