// One strategy as a card: status, today/month/year P&L, fund and position. Shared by
// the Strategies list (with Start/Pause) and the Overview (read-only, with a link).
import { allocationBudget, fundSizing, netCreditText, todayPnl, todayTitle, unitsText } from "./strategyData.js";
import { StatusMark, signedUsd, tone, usd } from "./strategyUi.jsx";
import "./strategies.css";

const universeOf = (s) => (s.universe?.length ? s.universe.join(", ") : s.selected_symbol || "—");

// Fund and position as the card shows them, or null for strategies sized another way.
export function cardSizing(s) {
  const f = fundSizing(s);
  if (!f) return null;
  return {
    fund: f.amount != null ? usd(f.amount) : "—",
    share: f.percent != null ? `${f.percent}% of equity` : null,
    position: unitsText(f.units, f.unit),
    basis: f.basis,
  };
}

// Today's P&L for a card: live (realized + open, from the live-positions row) when the
// caller has that row, else the directory's realized figure. `liveFailed` marks a
// failing live-positions poll, so the tooltip says so instead of "not loaded yet".
export const todayOf = (s, liveRow, liveFailed = false) => ({
  ...todayPnl(liveRow, s.session?.realized_pnl ?? s.session_pnl),
  liveFailed: Boolean(liveFailed),
});

export default function StrategyCard({ s, today, selected = false, onSelect, children }) {
  today = today || todayOf(s);
  const size = cardSizing(s);
  const credit = netCreditText(s.session?.entry_credit);
  const select = onSelect ? () => onSelect(s.key) : undefined;
  return (
    <article
      className={"card strat-card" + (selected ? " selected" : "") + (select ? "" : " static")}
      aria-label={s.name}
      onClick={select}
    >
      <div className="strat-card-head">
        <div>
          {select ? (
            <button
              className="strat-name"
              aria-pressed={selected}
              onClick={(e) => {
                e.stopPropagation();
                select();
              }}
            >
              {s.name}
            </button>
          ) : (
            <h3 className="strat-name">{s.name}</h3>
          )}
          <div className="strat-sub">{[s.category, universeOf(s)].filter(Boolean).join(" · ")}</div>
        </div>
        <StatusMark s={s} />
      </div>
      <dl className="strat-card-pnl">
        <div className="strat-card-today" title={todayTitle(today, { externalRunner: s.external_runner, liveFailed: today.liveFailed })}>
          <dt>{today.live ? (today.pending ? "Today so far" : "Today · live") : "Today · realized"}</dt>
          <dd className={tone(today.value)}>
            {signedUsd(today.value)}
            {today.approximate && <small className="strat-approx"> approx.</small>}
          </dd>
          {today.live && (
            <p className="strat-card-breakdown">
              Realized <span className={tone(today.realized)}>{signedUsd(today.realized)}</span>
              {" · "}Open <span className={tone(today.open)}>{signedUsd(today.open)}</span>
            </p>
          )}
          {credit && (
            <p
              className="strat-card-credit"
              title={`Booked entry credit: fill price per unit × quantity${Number.isFinite(s.session?.entry_credit?.multiplier) ? ` × ${s.session.entry_credit.multiplier}` : ""}`}
            >
              {credit}
            </p>
          )}
        </div>
        <div title="Realized P&L this month (New York dates)">
          <dt>Realized MTD</dt><dd className={tone(s.month_pnl)}>{signedUsd(s.month_pnl)}</dd>
        </div>
        <div title="Realized P&L this year (New York dates)">
          <dt>Realized YTD</dt><dd className={tone(s.year_pnl)}>{signedUsd(s.year_pnl)}</dd>
        </div>
      </dl>
      <dl className="strat-card-size">
        {size ? (
          <>
            <div><dt>Fund</dt><dd>{size.fund}</dd>{size.share && <p>{size.share}</p>}</div>
            <div><dt>Position</dt><dd>{size.position}</dd>{size.basis && <p>{size.basis === "today" ? "Today" : "Projected"}</p>}</div>
          </>
        ) : (
          <div><dt>Allocation</dt><dd>{usd(allocationBudget(s))}</dd></div>
        )}
      </dl>
      {children && (
        <div className="strat-card-actions" onClick={(e) => e.stopPropagation()}>
          {children}
        </div>
      )}
    </article>
  );
}

// The dashed card listing strategies still in development.
export function ComingSoonCard({ strategies }) {
  if (!strategies.length) return null;
  return (
    <article className="strat-card strat-card-soon" aria-label="Strategies in development">
      <h3>More strategies</h3>
      <p className="strat-sub">In development</p>
      <p className="strat-card-soon-list">{strategies.map((s) => s.name).join(", ")}</p>
    </article>
  );
}
