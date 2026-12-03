// One strategy as a card: status, today/month/year P&L, fund and position. Shared by
// the Strategies list (with Start/Pause) and the Overview (read-only, with a link).
import { allocationBudget, fundSizing, unitsText } from "./strategyData.js";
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

// Realized P&L today: the live ledger's figure when the caller has it, else the
// directory's holdings snapshot, else the legacy session figure.
export const realizedTodayOf = (s, liveRow) =>
  liveRow ? liveRow.realized_pnl : s.session?.realized_pnl ?? s.session_pnl;

export default function StrategyCard({ s, realizedToday, selected = false, onSelect, children }) {
  const size = cardSizing(s);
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
        <div>
          <dt>Today</dt>
          <dd
            className={tone(realizedToday)}
            title={realizedToday == null ? (s.external_runner ? "Tracked by the external runner, not this app" : "Realized P&L unavailable") : undefined}
          >
            {signedUsd(realizedToday)}
          </dd>
        </div>
        <div><dt>Month</dt><dd className={tone(s.month_pnl)}>{signedUsd(s.month_pnl)}</dd></div>
        <div><dt>Year</dt><dd className={tone(s.year_pnl)}>{signedUsd(s.year_pnl)}</dd></div>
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
