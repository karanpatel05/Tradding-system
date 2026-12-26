// The account at a glance: balances from the broker, and today's / this month's / this
// year's P&L across the strategies (the same figures as the Strategies page, added up).
import { signedUsd } from "./strategyUi.jsx";
import { unpricedNote } from "./unpriced.js";

const money = (n) =>
  n == null ? "—" : Number(n).toLocaleString("en-US", { style: "currency", currency: "USD" });
const tone = (n) => (n > 0 ? "pos" : n < 0 ? "neg" : "");

function Stat({ label, value, sub, color = "", className = "", title, extra }) {
  return (
    <div className={`stat ${className}`.trim()} title={title}>
      <div className="stat-label">{label}</div>
      <div className={`stat-value ${color}`}>{value}</div>
      {(sub || extra) && <div className="stat-sub muted">{sub}{extra}</div>}
    </div>
  );
}

const partial = (missing) => (missing ? `partial: ${missing} without data` : null);

// MTD and YTD come from each strategy's calendar, which folds in today's figure: that
// can hold open P&L and a provisional QQQ expiry, so say so as Today does.
const periodTitle = (span) =>
  `P&L this ${span} across all strategies, archived included, net of fees (New York dates). ` +
  "Includes today's figure, which can hold open and provisional P&L.";
const periodSub = (label, today, periods, unpriced, value) =>
  periods
    ? [
        `${label}, incl. today`,
        today?.provisional != null ? `incl. ${signedUsd(today.provisional)} provisional` : null,
        partial(periods.missing),
        unpricedNote(unpriced, value != null),
      ].filter(Boolean).join(" · ")
    : "Loading…";

export function PnlStats({ today, periods, onOpenPositions }) {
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
          unpricedNote(today?.unpriced, today?.value != null),
          today?.provisional != null ? `incl. ${signedUsd(today.provisional)} provisional` : null,
        ].filter(Boolean).join(" · ")}
        extra={onOpenPositions && <> · <button className="strat-inline-link" onClick={onOpenPositions}>By position</button></>}
      />
      <Stat
        label="MTD"
        value={periods?.month == null ? "—" : signedUsd(periods.month)}
        color={tone(periods?.month)}
        title={periodTitle("month")}
        sub={periodSub("This month", today, periods, periods?.monthUnpriced, periods?.month)}
      />
      <Stat
        label="YTD"
        value={periods?.year == null ? "—" : signedUsd(periods.year)}
        color={tone(periods?.year)}
        title={periodTitle("year")}
        sub={periodSub("This year", today, periods, periods?.yearUnpriced, periods?.year)}
      />
    </>
  );
}

export default function AccountSummary({ account, today, periods, modeLabel, onOpenPositions }) {
  return (
    <div className="overview-metrics account-summary" aria-label="Account summary">
      <Stat className="stat-feature" label="Equity" value={money(account?.net_liquidation)} sub={modeLabel} />
      <Stat label="Cash" value={money(account?.total_cash)} />
      <Stat label="Buying power" value={money(account?.buying_power)} />
      <PnlStats today={today} periods={periods} onOpenPositions={onOpenPositions} />
    </div>
  );
}
