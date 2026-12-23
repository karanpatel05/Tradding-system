import { useStrategyRecords } from "../hooks/useStrategies.js";
import { useAccountFigures } from "../hooks/useAccountFigures.js";
import MarketStatus from "./MarketStatus.jsx";
import MarketOverview from "./MarketOverview.jsx";
import StrategyCard from "./StrategyCard.jsx";
import AccountSummary from "./AccountSummary.jsx";
import { useAccountMode } from "../hooks/useAccountMode.js";
import { brokerLabel } from "./accountMode.js";

const money = (n) =>
  n == null
    ? "—"
    : Number(n).toLocaleString("en-US", { style: "currency", currency: "USD" });

const dateLabel = (iso) => {
  const d = iso ? new Date(iso + "T12:00:00Z") : new Date();
  return d.toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric", timeZone: iso ? "UTC" : "America/New_York" });
};
// Split-bar colours: the first strategy carries the accent, the rest step through neutrals.
const SEGMENTS = ["var(--accent)", "#71717a", "#3f3f46", "#52525b"];

export default function Dashboard({
  snapshot,
  account,
  accountError,
  feedConnected,
  onOpenStrategy,
  onOpenStrategies,
  onOpenAllocation,
  onOpenPositions,
  onConnections,
}) {
  // Strategy cards, funds and P&L (today live, month and year realized), shared with Positions.
  const { directory, listed, cards, todays, funds, today, periods } = useAccountFigures();
  const mode = useAccountMode();
  const comingSoon = listed.filter((s) => !s.ready);
  const records = useStrategyRecords(cards.map((s) => s.key));
  const acct = snapshot?.account || account;
  const hasSnapshot = snapshot != null;
  const netLiq = acct?.net_liquidation;
  const ytdReturn = netLiq == null ? null : Number(netLiq) - STARTING_EQUITY;
  const ytdPct = ytdReturn == null ? null : (ytdReturn / STARTING_EQUITY) * 100;
  return (
    <div className="dashboard">
      <header className="page-head">
        <div>
          <span className="strat-eyebrow"><i aria-hidden="true" />{dateLabel(directory.data?.session_date)} · New York session</span>
          <h1>Portfolio overview</h1>
          <p className="page-description">
            Your positions, strategies and execution health in one view.
          </p>
        </div>
        <MarketStatus status={snapshot?.market_status} />
      </header>
      {(!feedConnected || !hasSnapshot) && (
        <div className="banner warn" role="status">
          {hasSnapshot
            ? "Feed disconnected. Positions and strategy state show the last received snapshot."
            : "Waiting for a portfolio snapshot. Check Connections for market data and broker status."}
        </div>
      )}
      {accountError && !snapshot?.account && (
        <div className="banner warn" role="status">
          Account balances unavailable: {accountError}.{" "}
          <button className="link-btn" onClick={onConnections}>
            Open Connections
          </button>
        </div>
      )}
      <MarketOverview snapshot={feedConnected ? snapshot : null} />
      <AccountSummary account={acct} today={today} periods={periods} modeLabel={brokerLabel(mode)} />
      <section className="overview-strategies" aria-label="Strategies">
        <div className="overview-section-head">
          <div>
            <h2>Strategies</h2>
            <p>
              {cards.length
                ? `${cards.filter((s) => s.controls?.running ?? s.running).length} of ${cards.length} running`
                : directory.error ? "Strategy data unavailable" : "Loading…"}
              {funds?.amount != null ? ` · ${money(funds.amount)} in funds${funds.basis === "projected" ? " (projected)" : ""}` : ""}
              {funds?.parts?.length ? `, split ${funds.parts.map((p) => `${p.label} ${p.percent ?? "—"}%`).join(" · ")}` : ""}
              {funds && onOpenAllocation && <> · <button className="strat-inline-link" onClick={onOpenAllocation}>Edit split</button></>}
              {directory.data && directory.updating ? <span className="strat-updating"> · Updating…</span> : ""}
            </p>
          </div>
          <div className="overview-head-actions">
            {onOpenPositions && (
              <button className="btn strat-refresh" onClick={onOpenPositions}>Positions</button>
            )}
            {onOpenStrategies && (
              <button className="btn strat-refresh" onClick={onOpenStrategies}>All strategies</button>
            )}
          </div>
        </div>
        {funds?.parts?.length > 0 && (
          <div className="overview-split" aria-hidden="true">
            {funds.parts.map((p, i) => (
              <i key={p.label} style={{ width: `${Math.max(0, Math.min(100, p.percent || 0))}%`, background: SEGMENTS[i % SEGMENTS.length] }} />
            ))}
          </div>
        )}
        {directory.error && !directory.data ? (
          <div className="card empty">Could not load strategies: {directory.error}</div>
        ) : !directory.data ? (
          <div className="card empty" role="status">Loading strategies…</div>
        ) : (
          <div className="strat-cards">
            {cards.map((s, i) => (
              <StrategyCard key={s.key} s={s} today={todays[i]} record={records[s.key]}>
                <button className="strat-report-link" onClick={() => onOpenStrategy(s.key)}>
                  Open strategy <span aria-hidden="true">→</span>
                </button>
              </StrategyCard>
            ))}
          </div>
        )}
        {comingSoon.length > 0 && (
          <p className="overview-soon" title={comingSoon.map((s) => s.name).join(", ")}>
            {comingSoon.length} more {comingSoon.length === 1 ? "strategy" : "strategies"} in development
          </p>
        )}
      </section>
    </div>
  );
}
