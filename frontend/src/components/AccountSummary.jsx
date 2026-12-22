// The account at a glance: balances from the broker, and today's / this month's / this
// year's P&L across the strategies (the same figures as the Strategies page, added up).
import { signedUsd } from "./strategyUi.jsx";

const money = (n) =>
  n == null ? "—" : Number(n).toLocaleString("en-US", { style: "currency", currency: "USD" });
const tone = (n) => (n > 0 ? "pos" : n < 0 ? "neg" : "");

function Stat({ label, value, sub, color = "", className = "", title }) {
  return (
    <div className={`stat ${className}`.trim()} title={title}>
      <div className="stat-label">{label}</div>
      <div className={`stat-value ${color}`}>{value}</div>
      {sub && <div className="stat-sub muted">{sub}</div>}
    </div>
  );
}

const partial = (missing) => (missing ? `partial: ${missing} without data` : null);

export function PnlStats({ today, periods }) {
  return (
    <>
      <Stat
        label="Today"
        value={today?.value == null ? "—" : signedUsd(today.value)}
        color={tone(today?.value)}
        title="Today's P&L across strategies, net of fees"
        sub={[
          today?.live ? "Realized + open" : "Realized today",
          partial(today?.missing),
          today?.provisional != null ? `incl. ${signedUsd(today.provisional)} provisional` : null,
        ].filter(Boolean).join(" · ")}
      />
      <Stat
        label="MTD"
        value={periods?.month == null ? "—" : signedUsd(periods.month)}
        color={tone(periods?.month)}
        title="Realized P&L this month across strategies, net of fees (New York dates)"
        sub={[periods ? "Realized this month" : "Loading…", partial(periods?.missing)].filter(Boolean).join(" · ")}
      />
      <Stat
        label="YTD"
        value={periods?.year == null ? "—" : signedUsd(periods.year)}
        color={tone(periods?.year)}
        title="Realized P&L this year across strategies, net of fees (New York dates)"
        sub={[periods ? "Realized this year" : "Loading…", partial(periods?.missing)].filter(Boolean).join(" · ")}
      />
    </>
  );
}

export default function AccountSummary({ account, today, periods, modeLabel }) {
  return (
    <div className="overview-metrics account-summary" aria-label="Account summary">
      <Stat className="stat-feature" label="Equity" value={money(account?.net_liquidation)} sub={modeLabel} />
      <Stat label="Cash" value={money(account?.total_cash)} />
      <Stat label="Buying power" value={money(account?.buying_power)} />
      <PnlStats today={today} periods={periods} />
    </div>
  );
}
