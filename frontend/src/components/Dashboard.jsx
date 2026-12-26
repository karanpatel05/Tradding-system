// Overview: the account only (ADR: one home per figure). Balances and Today / MTD / YTD,
// today's schedule (state and times, no money), system health and compact market tiles.
// Per-strategy figures live on Positions (today) and Strategies (history).
import { useAccountFigures } from "../hooks/useAccountFigures.js";
import { useSystemHealth } from "../hooks/useSystemHealth.js";
import MarketStatus from "./MarketStatus.jsx";
import MarketOverview from "./MarketOverview.jsx";
import AccountSummary from "./AccountSummary.jsx";
import TodaySchedule from "./TodaySchedule.jsx";
import SystemHealth from "./SystemHealth.jsx";
import { useAccountMode } from "../hooks/useAccountMode.js";
import { brokerLabel } from "./accountMode.js";
import { pickAccount } from "./accountData.js";

const dateLabel = (iso) => {
  const d = iso ? new Date(iso + "T12:00:00Z") : new Date();
  return d.toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric", timeZone: iso ? "UTC" : "America/New_York" });
};

export default function Dashboard({
  snapshot,
  account,
  accountError,
  feedConnected,
  onOpenStrategy,
  onOpenPositions,
  onNavigate,
  onConnections,
}) {
  const { directory, cards, today, periods } = useAccountFigures();
  const health = useSystemHealth(feedConnected);
  const mode = useAccountMode();
  const acct = pickAccount(snapshot?.account, account);
  return (
    <div className="dashboard">
      <header className="page-head">
        <div>
          <span className="strat-eyebrow"><i aria-hidden="true" />{dateLabel(directory.data?.session_date)} · New York session</span>
          <h1>Overview</h1>
          <p className="page-description">The account: what it's worth, how it did, and whether everything is healthy.</p>
        </div>
        <MarketStatus status={snapshot?.market_status} />
      </header>
      {accountError && !acct && (
        <div className="banner warn" role="status">
          Account balances unavailable, check Alpaca: {accountError}. P&L below comes from the app's own records.{" "}
          <button className="link-btn" onClick={onConnections}>Open Connections</button>
        </div>
      )}
      <AccountSummary account={acct} today={today} periods={periods} modeLabel={brokerLabel(mode)} onOpenPositions={onOpenPositions} />
      <div className="overview-pair">
        <TodaySchedule strategies={cards} onOpenStrategy={onOpenStrategy} />
        <SystemHealth rows={health.rows} onOpen={onNavigate} />
      </div>
      <MarketOverview snapshot={feedConnected ? snapshot : null} compact />
    </div>
  );
}
