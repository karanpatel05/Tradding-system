// One strategy, shown once with everything about it: status, today's P&L and its % of
// the fund, the booked net credit, month and year P&L, and the track record.
// StrategyCard is the compact Overview card; StrategyPanel is the full-width
// Strategies-page row that adds the rules, controls and today's legs.
import { capLine, allocationBudget, fundSizing, heldToExpiry, netCreditParts, pnlPercent, recordFigures, resultOpen, riskFigures, sessionDayLabel, todayPnl, todayTitle, unitsText } from "./strategyData.js";
import { StatusMark, pct, signedPercent, signedUsd, tone, usd } from "./strategyUi.jsx";
import "./strategies.css";

const universeOf = (s) => (s.universe?.length ? s.universe.join(", ") : s.selected_symbol || "—");
const fundOf = (s) => fundSizing(s)?.amount ?? null;
const shortDate = (iso) =>
  iso ? new Date(iso + "T12:00:00Z").toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" }) : null;

// Fund and position as the card shows them, or null for strategies sized another way.
export function cardSizing(s) {
  const f = fundSizing(s);
  if (!f) return null;
  return {
    fund: f.amount != null ? usd(f.amount) : "—",
    share: f.percent != null ? `${f.percent}% of funds` : null,
    position: unitsText(f.units, f.unit),
    basis: f.basis,
    cap: f.cap != null ? `max ${unitsText(f.cap, f.unit)}` : null,
    capLine: capLine(f.cap, f.unit),
  };
}

// Today's P&L for a card: live (realized + open, from the live-positions row) when the
// caller has that row, else the directory's realized figure. `liveFailed` marks a
// failing live-positions poll, so the tooltip says so instead of "not loaded yet".
export const todayOf = (s, liveRow, liveFailed = false) => ({
  ...todayPnl(liveRow, resultOpen(s.session) ? null : s.session?.realized_pnl ?? s.session_pnl, s.session?.pnl_status === "provisional"),
  liveFailed: Boolean(liveFailed),
});

// A signed percent of the strategy's fund next to a P&L figure, or nothing.
function PctOfFund({ value, fund, className = "strat-pct" }) {
  const p = pnlPercent(value, fund);
  if (p == null) return null;
  return <span className={`${className} ${tone(p)}`} title="Of today's fund for this strategy">{signedPercent(p)}</span>;
}

// The booked entry credit, highlighted: "Net credit received $1,782 · 0.33 × 54 × 100".
export function NetCredit({ s }) {
  const c = netCreditParts(s.session?.entry_credit);
  if (!c) return null;
  return (
    <div className="strat-credit" title="Booked entry credit: actual fill price per unit × contracts × multiplier">
      <span className="strat-credit-label">Net credit received</span>
      <b className="strat-credit-amount">{c.amount}</b>
      <small className="strat-credit-math">
        {c.price} × {c.qty} {c.qty === "1" ? "contract" : "contracts"}{c.multiplier != null ? ` × ${c.multiplier}` : ""}
      </small>
    </div>
  );
}

// The reason without the parts the notice already says (its title, and the settle line).
const heldReasonText = (h) => {
  let t = h.reason.replace(/^held to expiry( at max loss| \(pin day\)| \(expires worthless\))?:\s*/i, "");
  if (!h.settled && h.settles) t = t.replace(new RegExp(`[;,.]?\\s*${h.settles.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&")}\\s*$`, "i"), "");
  return t.charAt(0).toUpperCase() + t.slice(1);
};

// The held-to-expiry outcome in words (ADR-0022 held_kind).
const HELD_TITLE = { otm: "expires worthless", itm: "max loss", pin: "pin day", one_leg: "short leg closed, long expires" };

// A spread knowingly held to expiry at max loss: a calm, expected state, not an error.
// Shows the reason, the expected P&L at expiry and when it settles.
export function HeldNotice({ row, compact = false }) {
  const h = heldToExpiry(row);
  if (!h) return null;
  const day = sessionDayLabel(h.settlesOn);
  // Once the max loss is booked provisionally it is today's P&L; don't show a second figure.
  const booked = row?.pnl_status === "provisional";
  return (
    <div className={"strat-held" + (h.settled ? " settled" : "")} role="status">
      <div className="strat-held-head">
        <b>{(h.settled ? "Settled at expiry — " : "Held to expiry — ") + HELD_TITLE[h.kind]}</b>
        {booked
          ? <span className="strat-held-pnl booked">Booked as today's P&amp;L (provisional)</span>
          : h.expectedPnl == null
            ? <span className="strat-held-pnl booked">{h.kind === "one_leg" ? "No provisional figure; books at expiry" : "Outcome known once the broker reports assignment"}</span>
            : <span className={"strat-held-pnl " + tone(h.expectedPnl)}>{h.settled ? "" : "Expected "}{signedUsd(h.expectedPnl)}</span>}
      </div>
      {!compact && h.reason && <p className="strat-held-reason">{heldReasonText(h)}</p>}
      {!h.settled && <p className="strat-held-when">Settles {day ? `next morning (${day})` : "next morning"} · {h.settles}</p>}
    </div>
  );
}

// Today's figure with its % of fund, the live breakdown and the net credit.
function TodayBlock({ s, today, compact = false }) {
  const fund = fundOf(s);
  return (
    <div className="strat-card-today" title={todayTitle(today, { externalRunner: s.external_runner, liveFailed: today.liveFailed })}>
      <dt>{today.provisional ? "Today · provisional" : today.live ? (today.pending ? "Today so far" : "Today · live") : "Today · realized"}</dt>
      <dd className={tone(today.value)}>
        {signedUsd(today.value)}
        {today.approximate && <small className="strat-approx"> approx.</small>}
        <PctOfFund value={today.value} fund={fund} />
      </dd>
      {today.provisional && <p className="strat-card-breakdown strat-prov-note">Held to expiry, awaiting the broker&apos;s records</p>}
      {today.live && !today.provisional && (
        <p className="strat-card-breakdown">
          Realized <span className={tone(today.realized)}>{signedUsd(today.realized)}</span>
          {" · "}Open <span className={tone(today.open)}>{signedUsd(today.open)}</span>
        </p>
      )}
      <NetCredit s={s} />
      <HeldNotice row={s.session} compact={compact} />
    </div>
  );
}

// Month, year and win rate in one row, each with its context underneath.
function PeriodFigures({ s, record }) {
  const fund = fundOf(s);
  const r = recordFigures(record);
  return (
    <dl className="strat-periods">
      <div title="Realized P&L this month (New York dates)">
        <dt>MTD</dt>
        <dd className={tone(s.month_pnl)}>{signedUsd(s.month_pnl)}</dd>
        <PctOfFund value={s.month_pnl} fund={fund} className="strat-sub-pct" />
      </div>
      <div title="Realized P&L this year (New York dates)">
        <dt>YTD</dt>
        <dd className={tone(s.year_pnl)}>{signedUsd(s.year_pnl)}</dd>
        <PctOfFund value={s.year_pnl} fund={fund} className="strat-sub-pct" />
      </div>
      <div title={r ? `Winning ${r.unit} out of all recorded ${r.unit}` : "No recorded results yet"}>
        <dt>Win rate</dt>
        <dd>{r ? pct(r.winRate) : "—"}</dd>
        {r && r.wins != null && (
          <span className="strat-sub-pct">{r.source === "backtest" ? `backtest · ${r.wins} of ${r.count} trades` : `${r.wins} of ${r.count}`}</span>
        )}
      </div>
    </dl>
  );
}

// Compact card for the Overview.
export default function StrategyCard({ s, today, record, children }) {
  today = today || todayOf(s);
  const size = cardSizing(s);
  return (
    <article className="card strat-card static" aria-label={s.name}>
      <div className="strat-card-head">
        <div>
          <h3 className="strat-name">{s.name}</h3>
          <div className="strat-sub">{[s.category, universeOf(s)].filter(Boolean).join(" · ")}</div>
        </div>
        <StatusMark s={s} />
      </div>
      <dl className="strat-card-pnl">
        <TodayBlock s={s} today={today} compact />
      </dl>
      <PeriodFigures s={s} record={record} />
      <div className="strat-card-strip">
        {size ? (
          <>
            <span>Fund {size.fund}{size.share ? ` · ${size.share}` : ""}</span>
            <span>{size.position}{size.cap ? ` (${size.cap})` : ""}</span>
          </>
        ) : (
          <span>Allocation {usd(allocationBudget(s))}</span>
        )}
        {children}
      </div>
    </article>
  );
}

// The strategy's own risk rules: halt state (and reason, only when really halted), the
// daily-loss limit and how much of it today's realized loss has used, and the equity it
// sizes from. Renders nothing unless the server sends the strategy-specific shape.
export function RiskCard({ risk, openLabel = "Open positions" }) {
  const k = riskFigures(risk);
  if (!k) return null;
  return (
    <section className={"strat-risk" + (k.halted ? " halted" : "")} aria-label="Risk">
      <div className="strat-risk-head">
        <h4>Risk</h4>
        {k.halted ? <span className="strat-risk-halt">Halted</span> : <span className="strat-risk-ok">Not halted</span>}
      </div>
      {k.halted && <p className="strat-risk-reason">{k.haltReason || "The strategy reports a halt without a reason."}</p>}
      {!k.halted && k.breached && <p className="strat-risk-reason warn">Today's realized loss has reached the daily-loss limit.</p>}
      <dl className="strat-risk-figures">
        <div title={k.dailyLossRule || undefined}>
          <dt>Daily-loss limit</dt>
          <dd className={k.dailyLossLimit != null ? "neg" : ""}>{k.dailyLossLimit != null ? signedUsd(k.dailyLossLimit) : "None"}</dd>
          {k.dailyLossLimit != null && k.limitUsedPct != null && (
            <span className="strat-sub-pct">{k.limitUsedPct > 0 && k.limitUsedPct < 1 ? "<1" : Math.min(999, Math.round(k.limitUsedPct))}% used today</span>
          )}
        </div>
        <div>
          <dt>Realized today</dt>
          <dd className={tone(k.realizedToday)}>{signedUsd(k.realizedToday)}</dd>
        </div>
        <div title={k.equitySource || undefined}>
          <dt>Fund</dt>
          <dd>{k.equity != null ? usd(k.equity) : "—"}</dd>
          {(k.equityBasis || k.equitySource) && <span className="strat-sub-pct">{k.equityBasis || k.equitySource}</span>}
        </div>
        <div title={k.maxRiskRule || undefined}>
          <dt>Today's max loss</dt>
          <dd className={k.maxRisk != null ? "neg" : ""}>{k.maxRisk != null ? signedUsd(-Math.abs(k.maxRisk)) : "After entry"}</dd>
        </div>
        <div>
          <dt>{openLabel}</dt>
          <dd>{k.openPositions ?? "—"}</dd>
        </div>
      </dl>
      {k.dailyLossLimit == null && k.dailyLossRule && <p className="strat-risk-rule">No daily-loss limit: {k.dailyLossRule.replace(/^none:\s*/i, "")}</p>}
    </section>
  );
}

// What a strategy's open count counts: legs for an iron fly, spreads for a spread.
const openLabelOf = (s) => {
  const unit = fundSizing(s)?.unit;
  return unit === "fly" ? "Open legs" : unit === "spread" ? "Open spreads" : "Open positions";
};

// Full-width row for the Strategies page: rules and controls | P&L and record | legs.
export function StrategyPanel({ s, today, record, risk, actions, legs, onEditCap }) {
  today = today || todayOf(s);
  const size = cardSizing(s);
  const r = recordFigures(record);
  return (
    <article className="card strat-panel" aria-label={s.name}>
      <div className="strat-panel-about">
        <div className="strat-card-head">
          <div>
            <h3 className="strat-name">{s.name}</h3>
            <div className="strat-sub">{[s.category, universeOf(s)].filter(Boolean).join(" · ")}</div>
          </div>
          <StatusMark s={s} />
        </div>
        {s.description && <p className="strat-panel-desc">{s.description}</p>}
        <dl className="strat-panel-size">
          {size ? (
            <>
              <div><dt>Fund</dt><dd>{size.fund}</dd>{size.share && <p>{size.share}</p>}</div>
              <div><dt>Position</dt><dd>{size.position}</dd>
                {(size.basis || size.cap) && <p>{[size.basis === "today" ? "Today" : size.basis ? "Projected" : null, size.cap].filter(Boolean).join(" · ")}</p>}</div>
              {size.capLine && (
                <div><dt>Daily cap</dt><dd>{size.capLine}</dd>
                  {onEditCap && <p><button className="strat-inline-link" onClick={onEditCap}>Edit</button></p>}</div>
              )}
            </>
          ) : (
            <div><dt>Allocation</dt><dd>{usd(allocationBudget(s))}</dd></div>
          )}
        </dl>
        <RiskCard risk={risk} openLabel={openLabelOf(s)} />
        {actions && <div className="strat-panel-actions">{actions}</div>}
      </div>
      <div className="strat-panel-pnl">
        <dl className="strat-card-pnl">
          <TodayBlock s={s} today={today} />
        </dl>
        <PeriodFigures s={s} record={record} />
        <dl className="strat-periods strat-record">
          <div title={r?.drawdownPct != null ? "Largest peak-to-trough fall in the backtest" : "Largest fall from a running peak of recorded results"}>
            <dt>Max drawdown</dt>
            <dd className={tone(r?.drawdownUsd ?? r?.drawdownPct)}>
              {r ? (r.drawdownPct != null ? signedPercent(r.drawdownPct * 100) : r.drawdownUsd ? signedUsd(r.drawdownUsd) : usd(0)) : "—"}
            </dd>
          </div>
          <div>
            <dt>{r ? (r.unit === "trades" ? "Trades" : "Sessions") : "Sessions"}</dt>
            <dd>{r ? r.count : "—"}</dd>
            {r?.since && <span className="strat-sub-pct">since {shortDate(r.since)}</span>}
          </div>
          <div title={r?.source === "backtest" ? "Backtest net P&L" : "Net of recorded results"}>
            <dt>Net</dt>
            <dd className={tone(r?.net)}>{signedUsd(r?.net)}</dd>
          </div>
        </dl>
      </div>
      <div className="strat-panel-legs">{legs}</div>
    </article>
  );
}
