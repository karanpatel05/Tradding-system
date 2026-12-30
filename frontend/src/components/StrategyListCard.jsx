// One strategy on the Strategies list: what it is, whether it's on, how big it trades and
// how it has done, with its backtest apart below. No live legs or today's P&L (Positions).
import { capLine, fundSizing, realRecord, unitsText, allocationBudget } from "./strategyData.js";
import { basisText, closePosition } from "./strategySwitch.js";
import { StatusMark, pct, signedUsd, tone, usd } from "./strategyUi.jsx";
import StrategySwitch from "./StrategySwitch.jsx";
import PauseNotice from "./PauseNotice.jsx";
import { usePauseWaiting, useShown } from "../hooks/usePauseNotices.js";
import RangeEdgeNotes from "./RangeEdgeNotes.jsx";
import { useRangeEdge } from "../hooks/useRangeEdge.js";
import HeldContracts from "./HeldContracts.jsx";
import { PartBoundary } from "./ErrorBoundary.jsx";
import StrategyRules from "./onepage/StrategyRules.jsx";
import { BacktestBand } from "./onepage/Backtest.jsx";
import { RANGE_EDGE_KEY, cardReason, isQqqSpread, switchNote } from "./rangeEdge.js";
import "./strategies-redesign.css";
import { closedOutside, closedOutsideText } from "./closedOutside.js";
import { unpricedCount, unpricedNote } from "./unpriced.js";

const etTime = (ms) => `${new Date(ms).toLocaleTimeString("en-US", { timeZone: "America/New_York", hour: "2-digit", minute: "2-digit", hourCycle: "h23" })} ET`;
const universeOf = (s) => (s.universe?.length ? s.universe.join(", ") : s.selected_symbol || "—");

export default function StrategyListCard({ s: row, record, busy, reload, onTurnOn, onTurnOff, onDetails, onEditCap, onEditLimit, onOpenPositions, live, backtests, onOpenBacktest }) {
  const s = useShown(row);
  const pausing = usePauseWaiting(s.key);
  const f = fundSizing(s);
  const r = realRecord(record);
  // The list or the live answer, whichever knows of a close at Alpaca first.
  const liveRow = live?.snapshot?.strategies?.[s.key];
  const outside = closedOutside(liveRow) === "waiting" ? liveRow : s.session;
  const unbooked = closedOutside(outside) === "waiting";
  const edge = useRangeEdge(s.key, reload);
  // Range-edge's tiles use the short forms, which fit on a phone.
  const short = s.key === RANGE_EDGE_KEY;
  const cap = !f ? null : short && f.cap != null ? String(f.cap) : capLine(f.cap, f.unit);
  return (
    <article className="card sr-card" aria-label={s.name}>
      <div className="sr-card-head">
        <div>
          <h3 className="strat-name">{s.name}</h3>
          <div className="strat-sub">{[s.category, universeOf(s)].filter(Boolean).join(" · ")}</div>
        </div>
        <div className="sr-card-state">
          <StatusMark s={s} />
          {s.external_runner ? <span className="muted small">Runs externally</span>
            : <StrategySwitch s={s} busy={busy || pausing} note={switchNote(s, edge.pair)} onTurnOn={onTurnOn} onTurnOff={onTurnOff} />}
        </div>
      </div>
      <PauseNotice keyName={s.key} s={row} />
      {live && isQqqSpread(s.key) && <HeldContracts name={s.name} openLegs={s.holdings ? s.holdings.open_legs : 0}
        row={live.snapshot?.strategies?.[s.key]} loading={!live.snapshot && !live.error}
        asOf={live.error && live.receivedAt ? etTime(live.receivedAt) : null}
        unsure={unbooked} />}
      {closedOutsideText(outside, s.holdings?.open_legs) && <p className={unbooked && s.holdings?.open_legs > 0 ? "re-warn" : "sr-desc"} role="status">{closedOutsideText(outside, s.holdings?.open_legs)}</p>}
      {cardReason(s) && <p className="sr-blocked">{cardReason(s)}</p>}
      {s.description && <p className="sr-desc">{s.description}</p>}
      <PartBoundary name="The rules"><StrategyRules keyName={s.key} name={s.name} /></PartBoundary>
      <dl className="sr-figs">
        {f ? (
          <>
            <div><dt>Fund</dt><dd>{f.amount != null ? usd(f.amount) : "—"}</dd>{f.percent != null && <p>{f.percent}% of account equity</p>}</div>
            <div><dt>Position</dt><dd>{short && f.units === 0 ? "0" : unitsText(f.units, f.unit)}</dd><p>{basisText(f.basis) || "—"}</p></div>
            <div><dt>Daily cap</dt><dd>{cap || "None"}</dd>
              {onEditCap && <p><button className="strat-inline-link" onClick={onEditCap}>Edit</button></p>}</div>
          </>
        ) : (
          <div><dt>Allocation</dt><dd>{usd(allocationBudget(s))}</dd></div>
        )}
        <div title="Realized this month (New York dates), net of fees"><dt>This month</dt><dd className={tone(s.month_pnl)}>{signedUsd(s.month_pnl)}</dd>
          {unpricedCount(s, "month_unpriced_count") > 0 && <p className="unpriced-note">{unpricedNote(unpricedCount(s, "month_unpriced_count"), s.month_pnl != null)}</p>}</div>
        <div title="Realized this year (New York dates), net of fees"><dt>This year</dt><dd className={tone(s.year_pnl)}>{signedUsd(s.year_pnl)}</dd>
          {unpricedCount(s, "year_unpriced_count") > 0 && <p className="unpriced-note">{unpricedNote(unpricedCount(s, "year_unpriced_count"), s.year_pnl != null)}</p>}</div>
        <div title={r ? `Winning ${r.unit} out of all recorded ${r.unit}` : "No recorded results yet"}>
          <dt>Win rate</dt><dd>{r ? pct(r.winRate) : "—"}</dd>
          {r && r.wins != null && <p>{`${r.wins} of ${r.count}`}</p>}
        </div>
      </dl>
      {s.key === RANGE_EDGE_KEY && <RangeEdgeNotes s={s} {...edge} onEditLimit={onEditLimit} />}
      {s.holdings?.open_legs > 0 && !unbooked && <p className="sr-desc">{closePosition(s)}</p>}
      <div className="sr-actions">
        {onDetails && <button className="btn" onClick={onDetails} aria-label={`Details for ${s.name}`}>Details</button>}
        {onOpenPositions && !s.external_runner && <button className="strat-inline-link" onClick={onOpenPositions}>Today's position →</button>}
      </div>
      {backtests && <PartBoundary name="The backtest"><BacktestBand state={backtests} keyName={s.key} onOpen={onOpenBacktest} /></PartBoundary>}
    </article>
  );
}
