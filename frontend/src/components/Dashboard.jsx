import { useEffect, useState } from "react";
import { api } from "../api.js";
import MarketStatus from "./MarketStatus.jsx";
import MarketOverview from "./MarketOverview.jsx";
import StrategyCard, { ComingSoonCard, todayOf } from "./StrategyCard.jsx";
import { useLiveStrategyPositions } from "./LiveStrategyPositions.jsx";
import { fundSizing, fundTotals, withReplacements } from "./strategyData.js";

const money = (n) =>
  n == null
    ? "—"
    : Number(n).toLocaleString("en-US", { style: "currency", currency: "USD" });
const tone = (n) => (n > 0 ? "pos" : n < 0 ? "neg" : "");
const signed = (n, text) => (n > 0 ? `+${text}` : text);

const dateLabel = (iso) => {
  const d = iso ? new Date(iso + "T12:00:00Z") : new Date();
  return d.toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric", timeZone: iso ? "UTC" : "America/New_York" });
};
// Split-bar colours: the first strategy carries the accent, the rest step through neutrals.
const SEGMENTS = ["var(--accent)", "#71717a", "#3f3f46", "#52525b"];

// The strategy directory (cards, funds, P&L), refreshed every 30 seconds.
function useStrategyDirectory() {
  const [state, setState] = useState({ data: null, error: null });
  useEffect(() => {
    let alive = true;
    const load = () =>
      api
        .strategies()
        .then((data) => alive && setState({ data, error: null }))
        .catch((e) => alive && setState((last) => ({ ...last, error: e.message })));
    load();
    const timer = setInterval(load, 30000);
    return () => {
      alive = false;
      clearInterval(timer);
    };
  }, []);
  return state;
}

// Equity the account started the year with. YTD return is measured against it,
// so deposits or withdrawals would show up as return.
const STARTING_EQUITY = 100000;

function Stat({ label, value, sub, color = "", className = "" }) {
  return (
    <div className={`stat ${className}`.trim()}>
      <div className="stat-label">{label}</div>
      <div className={`stat-value ${color}`}>{value}</div>
      <div className="stat-sub muted">{sub}</div>
    </div>
  );
}

export default function Dashboard({
  snapshot,
  account,
  accountError,
  feedConnected,
  auth,
  onOpenStrategy,
  onOpenStrategies,
  onOpenAllocation,
  onConnections,
}) {
  const directory = useStrategyDirectory();
  // Same view of replaced strategies as the Strategies page (SPY once XSP is live).
  const listed = withReplacements(directory.data?.strategies || []);
  const cards = listed.filter((s) => s.ready && !s.archived);
  const comingSoon = listed.filter((s) => !s.ready);
  const funds = fundTotals(listed);
  // Live P&L for the cards: the same live-positions poll as the Strategies page.
  const live = useLiveStrategyPositions(cards.some((s) => !s.external_runner), directory.data?.session_date);
  const liveRow = (key) => (live.error ? undefined : live.snapshot?.strategies?.[key]);
  const fundRows = cards
    .map((s) => ({ key: s.key, name: s.name, f: fundSizing(s) }))
    .filter((r) => r.f);
  const strategies = snapshot?.strategies || [];
  const positions = snapshot?.positions || [];
  const active = strategies.filter((s) => s.running);
  const allocated = active.reduce(
    (total, s) => total + (s.capital_allocation || 0),
    0,
  );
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
      <div className="overview-metrics">
        <Stat
          className="stat-feature"
          label="Portfolio YTD return"
          value={ytdReturn == null ? "—" : signed(ytdReturn, money(ytdReturn))}
          sub={
            <>
              {ytdPct != null && (
                <b className={`stat-pct ${tone(ytdPct)}`}>
                  {signed(ytdPct, `${ytdPct.toFixed(2)}%`)}
                </b>
              )}
              {ytdPct != null && " · "}
              from ${STARTING_EQUITY.toLocaleString("en-US")} start
            </>
          }
          color={tone(ytdReturn)}
        />
        <Stat
          label="Net liquidation"
          value={money(acct?.net_liquidation)}
          sub="Alpaca paper · shared account"
        />
        <Stat
          label="Unrealized P&L"
          value={money(acct?.unrealized_pnl)}
          sub="Account positions"
          color={tone(acct?.unrealized_pnl)}
        />
        <Stat
          label="Buying power"
          value={money(acct?.buying_power)}
          sub="Account buying power"
        />
        <Stat
          label="Active strategies"
          value={hasSnapshot ? `${active.length} / ${strategies.length}` : "—"}
          sub={hasSnapshot ? "From portfolio snapshot" : "Awaiting data"}
        />
      </div>
      <section className="overview-strategies" aria-label="Strategies">
        <div className="overview-section-head">
          <div>
            <h2>Strategies</h2>
            <p>
              {cards.length
                ? `${cards.filter((s) => s.controls?.running ?? s.running).length} of ${cards.length} running`
                : directory.error ? "Strategy data unavailable" : "Loading…"}
              {funds?.amount != null ? ` · ${money(funds.amount)} allocated${funds.basis === "projected" ? " (projected)" : ""}` : ""}
            </p>
          </div>
          {onOpenStrategies && (
            <button className="btn strat-refresh" onClick={onOpenStrategies}>All strategies</button>
          )}
        </div>
        {directory.error && !directory.data ? (
          <div className="card empty">Could not load strategies: {directory.error}</div>
        ) : !directory.data ? (
          <div className="card empty" role="status">Loading strategies…</div>
        ) : (
          <div className="strat-cards">
            {cards.map((s) => (
              <StrategyCard key={s.key} s={s} today={todayOf(s, liveRow(s.key))}>
                <button className="strat-report-link" onClick={() => onOpenStrategy(s.key)}>
                  Open strategy <span aria-hidden="true">→</span>
                </button>
              </StrategyCard>
            ))}
            <ComingSoonCard strategies={comingSoon} />
          </div>
        )}
      </section>
      <div className="operator-grid">
        <div className="operator-primary">
          <section className="card">
            <div className="card-head">
              <h2>Open positions</h2>
              <span className="count-pill">
                {hasSnapshot
                  ? `${positions.length} app-owned`
                  : "Awaiting data"}
              </span>
            </div>
            {!hasSnapshot || positions.length === 0 ? (
              <div className="empty">
                <div className="empty-title">
                  {hasSnapshot ? "No open positions" : "Positions unavailable"}
                </div>
                <p className="small">
                  {hasSnapshot
                    ? "Positions appear here when a strategy trades."
                    : "A portfolio snapshot is required to display positions."}
                </p>
              </div>
            ) : (
              <div className="table-scroll">
                <table className="table">
                  <thead>
                    <tr>
                      <th>Symbol / strategy</th>
                      <th>Side</th>
                      <th>Quantity</th>
                      <th>Entry</th>
                      <th>Source</th>
                    </tr>
                  </thead>
                  <tbody>
                    {positions.map((p, i) => (
                      <tr key={`${p.symbol}-${i}`}>
                        <td>
                          {p.strategy_key ? (
                            <button
                              className="link-btn"
                              onClick={() => onOpenStrategy(p.strategy_key)}
                            >
                              {p.symbol}
                            </button>
                          ) : (
                            <b>{p.symbol}</b>
                          )}
                          <div className="small muted">
                            {strategies.find((s) => s.key === p.strategy_key)
                              ?.name ||
                              p.strategy_key ||
                              "—"}
                          </div>
                        </td>
                        <td
                          className={
                            p.side === "long"
                              ? "pos"
                              : p.side === "short"
                                ? "neg"
                                : ""
                          }
                        >
                          {p.side || "—"}
                        </td>
                        <td className="num">{p.quantity ?? "—"}</td>
                        <td className="num">{money(p.entry_price)}</td>
                        <td>
                          <span className="pill idle">{p.source || "—"}</span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
          <section className="card">
            <div className="card-head">
              <h2>Account balances</h2>
              <span className="small muted">
                {acct?.currency || "USD"} · shared account
              </span>
            </div>
            <dl className="account-details">
              {[
                ["Cash", acct?.total_cash],
                ["Available funds", acct?.available_funds],
                ["Position value", acct?.gross_position_value],
                ["Realized P&L", acct?.realized_pnl],
                ["Initial margin", acct?.init_margin],
                ["Maintenance margin", acct?.maint_margin],
              ].map(([label, value]) => (
                <div key={label}>
                  <dt>{label}</dt>
                  <dd>{money(value)}</dd>
                </div>
              ))}
            </dl>
          </section>
        </div>
        <aside className="operator-secondary">
          {funds ? (
            <section className="card">
              <div className="card-head">
                <h2>Fund allocation</h2>
                {onOpenAllocation && (
                  <button className="link-btn" onClick={onOpenAllocation}>Edit split</button>
                )}
              </div>
              <div className="allocation-total">
                {money(funds.amount)}
                <div className="small muted">
                  {funds.basis === "today" ? "From today's 09:30 snapshot" : funds.basis === "projected" ? "Projected at live equity" : "Account equity unavailable"}
                </div>
              </div>
              {fundRows.map((r, i) => (
                <div className="allocation-row" key={r.key}>
                  <div>
                    <span>{r.name}</span>
                    <b>{r.f.percent != null ? `${r.f.percent}% · ` : ""}{money(r.f.amount)}</b>
                  </div>
                  <div className="allocation-track">
                    <i style={{ width: `${Math.max(0, Math.min(100, r.f.percent || 0))}%`, background: SEGMENTS[i % SEGMENTS.length] }} />
                  </div>
                </div>
              ))}
              <p className="panel-note">Each strategy sizes its trades from its fund, set by percentage on the Allocation tab.</p>
            </section>
          ) : (
            <section className="card">
              <h2>Capital allocation</h2>
              <div className="allocation-total">
                {hasSnapshot ? money(allocated) : "—"}
                <div className="small muted">budgeted to running strategies</div>
              </div>
              {active.map((s) => (
                <div className="allocation-row" key={s.key}>
                  <div>
                    <span>{s.name}</span>
                    <b>{money(s.capital_allocation)}</b>
                  </div>
                  <div className="allocation-track">
                    <i
                      style={{
                        width: `${allocated > 0 ? Math.min(100, Math.max(0, (s.capital_allocation / allocated) * 100)) : 0}%`,
                      }}
                    />
                  </div>
                </div>
              ))}
              <p className="panel-note">
                Strategy budgets are not a measure of actual portfolio exposure.
              </p>
            </section>
          )}
          <section className="card">
            <div className="card-head">
              <h2>System health</h2>
              <button className="link-btn" onClick={onConnections}>
                Details
              </button>
            </div>
            <dl className="health-list">
              <div>
                <dt>Snapshot feed</dt>
                <dd>
                  <span className={`pill ${feedConnected ? "live" : "idle"}`}>
                    {feedConnected ? "Connected" : "Offline"}
                  </span>
                </dd>
              </div>
              <div>
                <dt>Tastytrade market data</dt>
                <dd>
                  <span className={`pill ${auth?.connected ? "live" : "idle"}`}>
                    {auth?.connected ? "Verified" : "Unverified"}
                  </span>
                </dd>
              </div>
              <div>
                <dt>Execution broker</dt>
                <dd>Alpaca paper</dd>
              </div>
            </dl>
            <p className="panel-note">
              Connection and order-routing details are available in Connections.
            </p>
          </section>
        </aside>
      </div>
    </div>
  );
}
