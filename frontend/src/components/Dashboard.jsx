import { useStrategies, useStrategyRecords } from "../hooks/useStrategies.js";
import MarketStatus from "./MarketStatus.jsx";
import MarketOverview from "./MarketOverview.jsx";
import StrategyCard, { todayOf } from "./StrategyCard.jsx";
import { useLiveStrategyPositions } from "./LiveStrategyPositions.jsx";
import { fundTotals, listedStrategies, pnlPercent, provisionalPart, sumKnown } from "./strategyData.js";
import { signedPercent, signedUsd } from "./strategyUi.jsx";
import { useAccountMode } from "../hooks/useAccountMode.js";
import { brokerLabel } from "./accountMode.js";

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
  onOpenStrategy,
  onOpenStrategies,
  onOpenAllocation,
  onConnections,
}) {
  // Strategy cards, funds and P&L, refreshed every 30 seconds through the shared cache.
  const directory = useStrategies({ refreshMs: 30000 });
  const mode = useAccountMode();
  // Same list as the Strategies page (removed strategies left out).
  const listed = listedStrategies(directory.data?.strategies || []);
  const cards = listed.filter((s) => s.ready && !s.archived);
  const comingSoon = listed.filter((s) => !s.ready);
  const funds = fundTotals(listed);
  // Live P&L for the cards: the same live-positions poll as the Strategies page.
  const live = useLiveStrategyPositions(cards.some((s) => !s.external_runner), directory.data?.session_date);
  const liveRow = (key) => (live.error ? undefined : live.snapshot?.strategies?.[key]);
  const records = useStrategyRecords(cards.map((s) => s.key));
  const todays = cards.map((s) => todayOf(s, liveRow(s.key), Boolean(live.error)));
  const todayTotal = sumKnown(todays.map((t) => t.value));
  const todayPct = pnlPercent(todayTotal, funds?.amount);
  const todayProvisional = provisionalPart(todays);
  // Strategies without a figure are left out of the total; say so rather than hide it.
  const todayMissing = todayTotal == null ? 0 : todays.filter((t) => t.value == null).length;
  const strategies = snapshot?.strategies || [];
  const positions = snapshot?.positions || [];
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
          label="Net liquidation"
          value={money(netLiq)}
          sub={
            <>
              {ytdReturn != null && (
                <b className={`stat-pct ${tone(ytdReturn)}`}>
                  {signed(ytdReturn, money(ytdReturn))} ({signed(ytdPct, `${ytdPct.toFixed(2)}%`)})
                </b>
              )}
              {ytdReturn != null ? " YTD" : `From $${STARTING_EQUITY.toLocaleString("en-US")} start`}
              {acct?.total_cash != null && ` · cash ${money(acct.total_cash)}`}
            </>
          }
        />
        <Stat
          label="Today's strategy P&L"
          value={todayTotal == null ? "—" : signed(todayTotal, money(todayTotal))}
          color={tone(todayTotal)}
          sub={[
            todayPct != null ? `${signedPercent(todayPct)} of ${money(funds.amount)} in funds` : todays.some((t) => t.live) ? "Realized + open" : "Realized today",
            todayMissing ? `partial: ${todayMissing} without data` : null,
            todayProvisional != null ? `incl. ${signedUsd(todayProvisional)} provisional` : null,
          ].filter(Boolean).join(" · ")}
        />
        <Stat
          label="Buying power"
          value={money(acct?.buying_power)}
          sub={`${brokerLabel(mode)} · shared account`}
        />
        <Stat
          label="Open positions"
          value={hasSnapshot ? positions.length : "—"}
          sub={hasSnapshot ? (positions.length ? "App-owned legs" : "None open right now") : "Awaiting data"}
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
              {funds?.amount != null ? ` · ${money(funds.amount)} in funds${funds.basis === "projected" ? " (projected)" : ""}` : ""}
              {funds?.parts?.length ? `, split ${funds.parts.map((p) => `${p.label} ${p.percent ?? "—"}%`).join(" · ")}` : ""}
              {funds && onOpenAllocation && <> · <button className="strat-inline-link" onClick={onOpenAllocation}>Edit split</button></>}
              {directory.data && directory.updating ? <span className="strat-updating"> · Updating…</span> : ""}
            </p>
          </div>
          {onOpenStrategies && (
            <button className="btn strat-refresh" onClick={onOpenStrategies}>All strategies</button>
          )}
        </div>
        {funds?.parts?.length > 0 && (
          <div className="overview-split" aria-hidden="true">
            {funds.parts.map((p, i) => (
              <i key={p.label} style={{ width: `${Math.max(0, Math.min(100, p.percent || 0))}%`, background: SEGMENTS[i % SEGMENTS.length] }} />
            ))}
          </div>
        )}
        {directory.error && !directory.data ? (
          <div className="card empty">Could not load strategies: {directory.error}</div>
        ) : !directory.data ? (
          <div className="card empty" role="status">Loading strategies…</div>
        ) : (
          <div className="strat-cards">
            {cards.map((s, i) => (
              <StrategyCard key={s.key} s={s} today={todays[i]} record={records[s.key]}>
                <button className="strat-report-link" onClick={() => onOpenStrategy(s.key)}>
                  Open strategy <span aria-hidden="true">→</span>
                </button>
              </StrategyCard>
            ))}
          </div>
        )}
        {comingSoon.length > 0 && (
          <p className="overview-soon" title={comingSoon.map((s) => s.name).join(", ")}>
            {comingSoon.length} more {comingSoon.length === 1 ? "strategy" : "strategies"} in development
          </p>
        )}
      </section>
      <div className="overview-positions">
        <div>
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
        </div>
      </div>
    </div>
  );
}
