import { useEffect, useState } from "react";
import { api } from "../api.js";
import { signedUsd, tone } from "./strategyUi.jsx";
import { NOT_KNOWN, contractName, parseContract, sideWord } from "./contracts.js";
import { closedOutside } from "./closedOutside.js";
import { PRICE_UNKNOWN } from "./unpriced.js";

const refreshMs = 5000;
const nyTime = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", hour: "numeric", minute: "2-digit", second: "2-digit",
  timeZoneName: "short",
});
const optionPrice = new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 4,
});
const premium = (value) => Number.isFinite(value) ? optionPrice.format(value) : "—";

const NOTHING_READ = { snapshot: null, receivedAt: null, error: false };
// While nothing is read, there is no answer: an old one must never pass for what is held now.
export const shownLive = (enabled, state) => (enabled ? state : NOTHING_READ);

export function useLiveStrategyPositions(enabled, refreshKey) {
  const [state, setState] = useState(NOTHING_READ);
  useEffect(() => {
    if (!enabled) {
      setState(NOTHING_READ);
      return undefined;
    }
    let active = true;
    let timer;
    let controller;
    async function poll() {
      controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 15000);
      try {
        const snapshot = await api.liveStrategyPositions(controller.signal);
        if (active) setState({ snapshot, receivedAt: Date.now(), error: false });
      } catch {
        if (active) setState((last) => ({ ...last, error: true }));
      } finally {
        clearTimeout(timeout);
        if (active) timer = setTimeout(poll, refreshMs);
      }
    }
    poll();
    return () => {
      active = false;
      clearTimeout(timer);
      controller.abort();
    };
  }, [enabled, refreshKey]);
  return shownLive(enabled, state);
}

export function pnlAwaitingExpiry(strategy) {
  return Boolean(strategy?.expiry_unconfirmed || strategy?.expiry?.status === "expiry_pending");
}

// Open P&L values an unquoted long leg at its last mark (or $0); the backend flags it.
export function pnlApproximate(strategy) {
  return Boolean(strategy?.approximate && Number.isFinite(strategy?.unrealized_pnl));
}

export function liveSessionPnl(strategy) {
  if (!Number.isFinite(strategy?.realized_pnl) || !Number.isFinite(strategy?.unrealized_pnl)) return null;
  return strategy.realized_pnl + strategy.unrealized_pnl;
}

function Contract({ symbol }) {
  const c = parseContract(symbol);
  if (!c) return symbol;
  return (
    <span title={symbol}>
      {contractName(c)}
      <small className="strat-leg-expiry">{c.expiry}</small>
    </span>
  );
}

function PnlFigure({ label, value, title, approx = false }) {
  return (
    <div>
      <dt title={title}>{label}</dt>
      <dd className={tone(value)}>{signedUsd(value)}{approx && <small className="strat-approx"> approx.</small>}</dd>
    </div>
  );
}

function PositionLegs({ name, legs, closed = false, stops = null, brokerUnread = false, openLegs = 0 }) {
  if (!Array.isArray(legs)) {
    return <p className="strat-live-empty">{closed ? "Closed positions unavailable" : NOT_KNOWN}</p>;
  }
  // The strategy list counts legs that aren't in this answer: not "nothing open".
  if (!closed && !legs.length && openLegs !== 0) return <p className="strat-live-empty">{NOT_KNOWN}</p>;
  if (!legs.length) {
    return <p className="strat-live-empty">{closed ? "No positions closed today" : brokerUnread ? "No open positions in the app's records. Alpaca can't confirm it right now." : "No open positions"}</p>;
  }
  // Broker stops (Positions only): a column when any open leg has one.
  const stopOf = (leg) => stops?.[String(leg.symbol).replace(/\s+/g, "")] || null;
  const showStops = !closed && legs.some((leg) => stopOf(leg));
  return (
    <div className="strat-leg-group">
      <h4>{closed ? "Closed today" : "Open positions"}</h4>
      <div className="table-scroll">
        <table className="table strat-legs" aria-label={name + (closed ? " legs closed today" : " open legs")}>
          <thead><tr>
            <th>Contract</th><th>Side</th><th className="num">Qty</th><th className="num">Entry</th>
            <th className="num" title={closed ? "Average exit price and latest recorded exit time" : undefined}>{closed ? "Exit" : "Mark"}</th>
            <th className="num">{closed ? "Realized" : "P&L"}</th>
            {showStops && <th>Broker stop</th>}
          </tr></thead>
          <tbody>
            {legs.map((leg, i) => {
              const pnl = closed ? leg.realized_pnl : leg.unrealized_pnl;
              const exitTime = closed && leg.exit_time ? Date.parse(leg.exit_time) : null;
              return (
                <tr key={leg.symbol + ":" + i}>
                  <td><Contract symbol={leg.symbol} /></td>
                  <td>{sideWord(leg)}</td>
                  <td className="num">{leg.quantity ?? "—"}</td>
                  <td className="num">{premium(leg.entry_price)}</td>
                  <td className="num">
                    {closed && leg.price_unknown && leg.exit_price == null ? PRICE_UNKNOWN : premium(closed ? leg.exit_price : leg.mark)}
                    {leg.outcome && <small className="strat-leg-time">{leg.outcome}</small>}
                    {!leg.outcome && Number.isFinite(exitTime) && <time dateTime={leg.exit_time} className="strat-leg-time">
                      {nyTime.format(exitTime)}
                    </time>}
                  </td>
                  <td className={"num " + tone(pnl)}
                    title={!closed && leg.approximate ? "No current quote: valued at its last mark this session, or $0" : undefined}>
                    {closed && leg.price_unknown && pnl == null ? PRICE_UNKNOWN : signedUsd(pnl)}{!closed && leg.approximate && <small className="strat-approx"> approx.</small>}
                  </td>
                  {showStops && <td className={stopOf(leg)?.warn ? "stop-warn" : undefined}>{stopOf(leg)?.text || "—"}</td>}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {!closed && legs.some((leg) => leg.mark == null) &&
        <p className="strat-caption">Waiting for a current quote on one or more legs.</p>}
    </div>
  );
}

// Notes and leg tables for one strategy's live row (open legs, then legs closed today).
export function StrategyLegs({ strategy, data, loading, stops = null, brokerUnread = false }) {
  return (
    <>
      {data?.inconsistent && <p className="strat-expiry-note" role="status">
        Ledger check: {data.inconsistent_reason}
      </p>}
      {data?.expiry && <p className="strat-expiry-note">
        {data.expiry.status === "shares_open"
          ? `The ${data.expiry.date} session received a ${data.expiry.shares > 0 ? "long" : "short"} position of ${Math.abs(data.expiry.shares)} shares. Final session P&L awaits the closing fill.`
          : data.expiry.review_required
            ? `The broker records for ${data.expiry.date} need review before final P&L can be calculated.`
            : `P&L excludes unsettled contracts. Awaiting Alpaca expiry records for the ${data.expiry.date} session.`}
      </p>}
      {data?.expiry_unconfirmed && !data.expiry && !closedOutside(data) && <p className="strat-expiry-note">
        Awaiting the final outcome of expired contracts.
      </p>}
      {loading || !data ? (
        <p className="strat-live-empty">{loading ? "Loading positions…" : NOT_KNOWN}</p>
      ) : <>
        <PositionLegs name={strategy.name} legs={data?.positions} stops={stops} brokerUnread={brokerUnread}
          openLegs={strategy.holdings ? strategy.holdings.open_legs : 0} />
        <PositionLegs name={strategy.name} legs={data?.closed_positions} closed />
      </>}
    </>
  );
}

// "Updated 6:42:22 PM EST", or the interruption notice, for a live-positions poll.
export function LiveUpdated({ live }) {
  const { receivedAt, error } = live;
  const time = receivedAt ? nyTime.format(receivedAt) : null;
  if (error) return <span className="strat-live-warning" role="status">
    {time ? `Updates interrupted · Showing snapshot from ${time}` : "Live updates unavailable · Retrying"}
  </span>;
  return time ? <span className="strat-live-updated">Updated {time}</span> : null;
}

export function PositionCard({ strategy, data, loading }) {
  const approx = pnlApproximate(data);
  return (
    <article className="card strat-live-card" aria-label={strategy.name + " live positions"}>
      <h3>{strategy.name}</h3>
      <dl className="strat-live-metrics">
        <PnlFigure label={pnlAwaitingExpiry(data) ? "P&L so far" : "Live P&L"} value={liveSessionPnl(data)}
          approx={approx} title={approx ? data.approximate_reason : undefined} />
        <PnlFigure label="Realized today" value={data?.realized_pnl}
          title="Includes fees already booked for this strategy, including on open legs." />
        <PnlFigure label="Open P&L" value={data?.unrealized_pnl}
          approx={approx} title={approx ? data.approximate_reason : undefined} />
      </dl>
      <StrategyLegs strategy={strategy} data={data} loading={loading} />
    </article>
  );
}

export default function LiveStrategyPositions({ strategies, live }) {
  const { snapshot, receivedAt, error } = live;
  const time = receivedAt ? nyTime.format(receivedAt) : null;
  return (
    <section className="strat-live" aria-label="Live strategy positions">
      <div className="strat-live-head">
        <h2>Strategy positions</h2>
        {error ? <span className="strat-live-warning" role="status">
          {time ? `Updates interrupted · Showing snapshot from ${time}` : "Live updates unavailable · Retrying"}
        </span> : time && <span>Updated {time}</span>}
      </div>
      <div className="strat-live-grid">
        {strategies.map((s) => <PositionCard key={s.key} strategy={s}
          data={snapshot?.strategies?.[s.key]} loading={!snapshot && !error} />)}
      </div>
    </section>
  );
}
