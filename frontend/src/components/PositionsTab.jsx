// Positions: what is open right now and what happened today, grouped by strategy.
// Today only (one home per figure): month/year are on Overview, rules and history on
// Strategies. Broker stops come from today's session (/sessions); today's orders from
// /api/orders/today once the server has it.
import { closeAdvice } from "./contracts.js";
import { isQqqSpread, movedText } from "./rangeEdge.js";
import { useEffect, useState } from "react";
import { api } from "../api.js";
import { useAccountFigures } from "../hooks/useAccountFigures.js";
import { useStrategyRisk } from "../hooks/useStrategies.js";
import { LiveUpdated, StrategyLegs, liveSessionPnl } from "./LiveStrategyPositions.jsx";
import { heldToExpiry, netCreditParts, riskFigures, unitsText, fundSizing, resultOpen, withoutOpenResults } from "./strategyData.js";
import { CLOSE_AT_ALPACA, closeByHand } from "./strategySwitch.js";
import { signedUsd, tone, usd } from "./strategyUi.jsx";
import { brokerWarning, missingFigures, missingOpen, nyDate, orderRows, stopsBySymbol, todayTotals } from "./positionsData.js";
import { usePositions } from "./charts/marketData.js";
import { countedRows, countedStrategies } from "./rangeEdge.js";
import { feesText, rowFees, totalFees } from "./feesData.js";
import { closedOutside, closedOutsideText } from "./closedOutside.js";
import { sumUnpriced, unpricedCount, unpricedNote } from "./unpriced.js";
import "./positions.css";

function Stat({ label, value, sub }) {
  return (
    <div className="stat">
      <div className="stat-label">{label}</div>
      <div className={`stat-value ${tone(value)}`}>{value == null ? "—" : signedUsd(value)}</div>
      {sub && <div className="stat-sub muted">{sub}</div>}
    </div>
  );
}

// Broker stops for today's session, re-read every 30 s.
function useStops(keys) {
  const [stops, setStops] = useState({});
  const joined = keys.join(",");
  useEffect(() => {
    let alive = true;
    const load = () => {
      const today = nyDate();
      Promise.all(joined.split(",").filter(Boolean).map((k) =>
        api.strategySessions(k).then((p) => [k, stopsBySymbol(p, today)], () => [k, {}])))
        .then((pairs) => alive && setStops(Object.fromEntries(pairs)));
    };
    load();
    const id = setInterval(load, 30000);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, [joined]);
  return stops;
}

// Today's orders; null while the server has no such endpoint (404), so the card hides.
function useOrdersToday() {
  const [orders, setOrders] = useState(undefined);
  useEffect(() => {
    let alive = true;
    const load = () => api.ordersToday().then(
      (list) => alive && setOrders(orderRows(list)),
      // 404: no such endpoint yet (hide the card). Anything else (503: Alpaca can't be
      // read): say "unavailable", never "no orders".
      (e) => alive && setOrders(e?.status === 404 ? null : "error"),
    );
    load();
    const id = setInterval(load, 15000);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, []);
  return orders;
}

function RiskToday({ risk }) {
  const r = riskFigures(risk);
  if (!r) return null;
  return (
    <div className="pos-risk" aria-label="Risk today">
      <h4>Risk today</h4>
      <dl>
        <div><dt>Max loss at entry</dt><dd>{r.maxRisk != null ? usd(r.maxRisk) : "After entry"}</dd></div>
        <div><dt>Daily-loss limit</dt><dd>{r.dailyLossLimit != null ? `${usd(Math.abs(r.dailyLossLimit))}${r.limitUsedPct != null ? ` · ${Math.round(r.limitUsedPct)}% used` : " · 0% used"}` : "None"}</dd></div>
        {r.halted && <div><dt>Halted</dt><dd className="neg">{r.haltReason || "Yes"}</dd></div>}
      </dl>
    </div>
  );
}

// "Realized: gross −$25.00 · fees $0.16 (est.) · net −$25.16" (gross − fees = net),
// and the estimated fees to close while legs are open. Hidden when the server sends no fees.
export function FeesLine({ data }) {
  const f = rowFees(data);
  if (!f) return null;
  const open = Array.isArray(data?.positions) && data.positions.length > 0;
  const closed = Array.isArray(data?.closed_positions) && data.closed_positions.length > 0;
  // Nothing traded today: no line of zeros.
  if (!open && !closed && f.fees === 0 && f.net === 0) return null;
  return (
    <p className="pos-fees small" aria-label="Fees today">
      Realized: gross <b className={tone(f.gross)}>{signedUsd(f.gross)}</b> · fees <b>{feesText(f.fees, f.status)}</b> · net{" "}
      <b className={tone(f.net)}>{signedUsd(f.net)}</b>
      {open && f.toClose > 0 && <> · est. fees to close <b>{feesText(f.toClose, "estimated")}</b></>}
    </p>
  );
}

// "Realized today excludes 1 trade, price unknown", for one strategy.
export function UnpricedLine({ data }) {
  const n = unpricedCount(data);
  if (!n) return null;
  return <p className="unpriced-note">Realized today: {unpricedNote(n, data.realized_pnl != null)}</p>;
}

function StrategyGroup({ s, data, loading, stale, stops, risk, onOpenStrategy, brokerUnread }) {
  const advice = isQqqSpread(s.key) && s.holdings ? closeAdvice({ openLegs: s.holdings.open_legs, legs: data?.positions, stale }) : null;
  const credit = netCreditParts(s.session?.entry_credit);
  const outside = closedOutsideText(data || s.session, data?.positions?.length ?? s.holdings?.open_legs);
  // Closed at Alpaca: whatever expiry said about it before no longer holds.
  const held = outside ? null : heldToExpiry(s.session);
  const holds = Array.isArray(data?.positions) ? data.positions.length > 0 : s.holdings?.open_legs > 0;
  const f = fundSizing(s);
  const pnl = liveSessionPnl(data);
  return (
    <section className="pos-group" aria-label={`${s.name} today`}>
      <header className="pos-group-head">
        <div className="pos-group-title">
          <h3>{s.name}</h3>
          <span className="muted small">
            {[f?.units != null ? unitsText(f.units, f.unit) : null, credit ? `net credit ${credit.amount}` : null].filter(Boolean).join(" · ")}
          </span>
        </div>
        <div className="pos-group-right">
          <b className={tone(pnl)}>{pnl == null ? "—" : signedUsd(pnl)}</b>
          {onOpenStrategy && <button className="strat-inline-link" onClick={() => onOpenStrategy(s.key)}>Strategy →</button>}
        </div>
      </header>
      <div className="pos-group-body">
        {outside && <p className={holds && closedOutside(data || s.session) === "waiting" ? "strat-expiry-note re-warn" : "strat-expiry-note"} role="status">{outside}</p>}
        {held && <p className="strat-expiry-note">
          Held to expiry{held.expectedPnl != null ? ` · expected ${signedUsd(held.expectedPnl)}` : ""} · settles {held.settlesOn || held.settles}
          {resultOpen(s.session) && <>. {held.kind === "one_leg" ? "Alpaca closed the sold option, and the bought one expires. " : ""}The result isn&apos;t known yet: it comes with the broker&apos;s records.</>}
        </p>}
        {movedText(s.session) && <p className="strat-expiry-note">{movedText(s.session)}</p>}
        <UnpricedLine data={data} />
        <FeesLine data={data} />
        {holds && closedOutside(data || s.session) !== "waiting" && <p className="strat-expiry-note">{closeByHand(s)}</p>}
        {advice && !(advice.ok && closedOutside(data || s.session) === "waiting") && <p className={advice.ok ? "strat-expiry-note" : "strat-expiry-note re-warn"}>{s.name}: {advice.text}</p>}
        <StrategyLegs strategy={s} data={data} loading={loading} stops={stops} brokerUnread={brokerUnread} />
        <RiskToday risk={risk} />
      </div>
    </section>
  );
}

export default function PositionsTab({ onOpenStrategy }) {
  const { directory, cards, live } = useAccountFigures();
  const tracked = cards.filter((s) => !s.external_runner);
  const keys = tracked.map((s) => s.key);
  const stops = useStops(keys);
  const risks = useStrategyRisk(keys);
  const orders = useOrdersToday();
  // A strategy that can't trade yet is listed below, but isn't part of the totals.
  const known = withoutOpenResults(live.snapshot?.strategies, tracked);
  const rows = countedRows(known, tracked);
  const totals = todayTotals(rows);
  const fees = totalFees(rows);
  const broker = usePositions();
  const warning = brokerWarning(broker.positions, broker.note, orders);
  const missing = live.snapshot ? missingFigures(rows, countedStrategies(tracked).map((s) => s.key)) : 0;
  const partialText = (n) => (n ? ` · partial: ${n} without data` : "");
  const partial = partialText(missing);
  const partialOpen = partialText(live.snapshot ? missingOpen(rows, countedStrategies(tracked).map((s) => s.key)) : 0);
  const unpriced = sumUnpriced(keys.map((k) => live.snapshot?.strategies?.[k]));
  const left = (value) => (unpriced ? ` · ${unpricedNote(unpriced, value != null)}` : "");
  return (
    <div className="dashboard positions-page">
      <header className="page-head">
        <div>
          <h1>Positions</h1>
          <p className="page-description">What's open right now and what happened today. Nothing older than today. {CLOSE_AT_ALPACA}</p>
        </div>
        <LiveUpdated live={live} />
      </header>
      {warning && <div className="banner warn" role="status">{warning}</div>}
      <div className="positions-periods" aria-label="Today">
        <Stat label="Today" value={totals.total} sub={"Realized + open" + partial + left(totals.total)} />
        <Stat label="Open P&L" value={totals.open} sub={"At current marks" + partialOpen} />
        <Stat label="Realized today" value={totals.realized} sub={"Net of fees" + partial + left(totals.realized)} />
        {fees && !(fees.fees === 0 && fees.net === 0) && (
          <div className="stat" aria-label="Fees today">
            <div className="stat-label">Fees today</div>
            <div className="stat-value">{feesText(fees.fees, "actual")}{fees.status !== "actual" && <small className="pos-est"> est.</small>}</div>
            <div className="stat-sub muted">Gross {signedUsd(fees.gross)} − fees = net {signedUsd(fees.net)}</div>
          </div>
        )}
      </div>
      {tracked.length === 0 ? (
        <div className="card empty">{directory.data ? "No strategy holdings are tracked by this app." : "Loading…"}</div>
      ) : tracked.map((s) => (
        <StrategyGroup key={s.key} s={s}
          data={known?.[s.key]}
          loading={!live.snapshot && !live.error}
          stale={live.error}
          stops={stops[s.key]}
          risk={risks[s.key]}
          brokerUnread={broker.positions === null || orders === "error"}
          onOpenStrategy={onOpenStrategy} />
      ))}
      {orders !== null && (
        <section className="card pos-orders" aria-label="Today's orders">
          <h2>Today's orders</h2>
          {orders === undefined ? <p className="muted small">Loading…</p>
            : orders === "error" ? <p className="muted small">Orders unavailable: the broker can't be read right now.</p>
            : orders.length === 0 ? <p className="muted small">No orders today.</p> : (
            <div className="table-scroll">
              <table className="table">
                <thead><tr><th>Time (ET)</th><th>Strategy</th><th>Order</th><th className="num">Qty</th><th className="num">Price</th><th>Status</th></tr></thead>
                <tbody>
                  {orders.map((o, i) => (
                    <tr key={`${o.at}-${i}`}>
                      <td className="num">{o.time}</td>
                      <td>{cards.find((s) => s.key === o.strategy_key)?.name || o.strategy_key || "—"}</td>
                      <td>{o.label || "—"}</td>
                      <td className="num">{o.qtyText}</td>
                      <td className="num">{o.priceText}</td>
                      <td>{o.status || "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}
    </div>
  );
}
