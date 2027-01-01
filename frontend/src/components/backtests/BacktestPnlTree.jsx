// One table for a daily backtest's P&L: each year opens into its months, each
// month into its days, and each day into the trade behind it (strikes, entry and
// exit prices, costs). Trade detail is fetched once, on the first day opened.
import { Fragment, useState } from "react";
import { api } from "../../api.js";
import { signedPercent, signedUsd, tone, usd } from "../strategyUi.jsx";
import { exitLabel, formatStrike, legLabel, legPnl, netCredit, qqqExitLabel, reasonLabel } from "./backtestTradeDetail.js";
import "./backtestPnlTree.css";

const monthFormat = new Intl.DateTimeFormat("en-US", { month: "long", timeZone: "UTC" });
const dayFormat = new Intl.DateTimeFormat("en-US", { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" });
const longDay = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const monthName = (month) => monthFormat.format(new Date(month + "-01T00:00:00Z"));
const dayName = (date) => dayFormat.format(new Date(date + "T00:00:00Z"));
// Match the report's Decimal rounding for annual totals that fall on a half cent.
const yearAmount = new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", roundingMode: "halfEven", signDisplay: "exceptZero",
});
const priceFormat = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4 });
const price = (n) => (n == null ? "—" : priceFormat.format(n));
const SESSION = { traded: "Closed trade", missing: "Missing data", skipped: "Rule skip", unresolved: "Unresolved exit" };
const COLS = 7;

function Chevron({ open }) {
  return (
    <svg className={"bt-tree-chev" + (open ? " open" : "")} width="16" height="16" viewBox="0 0 24 24" fill="none"
      stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="m9 18 6-6-6-6" />
    </svg>
  );
}

function Toggle({ open, onClick, children }) {
  return (
    <button type="button" className="bt-tree-toggle" aria-expanded={open} onClick={onClick}>
      <Chevron open={open} />
      {children}
    </button>
  );
}

export function Costs({ t }) {
  return (
    <dl className="bt-trade-costs">
      <div><dt>Gross</dt><dd className={tone(t.gross_pnl)}>{signedUsd(t.gross_pnl)}</dd></div>
      {t.commissions != null && <div><dt>Commissions</dt><dd>{usd(t.commissions)}</dd></div>}
      <div><dt>Fees</dt><dd>{usd(t.fees)}</dd></div>
      <div><dt>Net</dt><dd className={tone(t.net_pnl)}><b>{signedUsd(t.net_pnl)}</b></dd></div>
    </dl>
  );
}

export function FlyTrade({ t, underlying }) {
  if (t.status !== "traded") return <p className="bt-trade-note">No fly was entered on this day.</p>;
  if (!t.legs) {
    return (
      <>
        <p className="bt-trade-note">Strikes and leg prices were not recorded for this day.</p>
        <Costs t={t} />
      </>
    );
  }
  const modeled = t.legs.some((leg) => leg.entry_source === "model");
  const carried = t.legs.some((leg) => leg.entry_print_carried);
  const short = t.legs.find((leg) => leg.role === "short_call");
  const wing = t.legs.find((leg) => leg.role === "long_call");
  const wings = t.wing_width ?? (short && wing ? wing.strike - short.strike : null);
  const contracts = t.contracts ?? t.legs[0]?.qty ?? 1;
  return (
    <>
      <p className="bt-trade-summary">
        Iron fly, {contracts} contract{contracts === 1 ? "" : "s"}{wings != null && `, $${wings} wings`} ·{" "}
        {underlying} {price(t.spot_entry)} at entry, {price(t.spot_close)} at {underlying === "XSP" ? "settlement" : "close"} ·
        net credit {price(netCredit(t.legs))} per share
      </p>
      <table className="bt-trade-legs">
        <thead>
          <tr>
            <th scope="col">Leg</th>
            <th scope="col" className="num">Entry</th>
            <th scope="col" className="num">Exit</th>
            <th scope="col">Exit</th>
            <th scope="col" className="num">P&amp;L</th>
          </tr>
        </thead>
        <tbody>
          {t.legs.map((leg) => (
            <tr key={leg.role}>
              <td>
                {legLabel(leg)}
                {leg.entry_source === "model" && <sup title="Modeled price">*</sup>}
                {leg.entry_print_carried && <sup title="Entry print from before 09:45">†</sup>}
              </td>
              <td className="num">{price(leg.entry)}</td>
              <td className="num">{price(leg.exit)}</td>
              <td>{exitLabel(leg)}{leg.exit_method === "stop" && leg.exit_time ? ` ${leg.exit_time}` : ""}</td>
              <td className={"num " + tone(legPnl(leg))}>{signedUsd(legPnl(leg))}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="bt-trade-note">
        Prices are per share; leg P&amp;L is per contract before costs.
        {t.stop_multiple != null && ` Shorts stop at ${t.stop_multiple}× their entry.`}
        {modeled && " * No wing trade at entry, so its price is modeled."}
        {carried && " † No trade at 09:45, so the entry uses that leg's last trade from up to 15 minutes earlier."}
      </p>
      <Costs t={t} />
    </>
  );
}

export function QqqTrade({ t, costs = true }) {
  if (t.status !== "traded") {
    return <p className="bt-trade-note">{SESSION[t.status] ?? t.status}{t.reason ? `: ${reasonLabel(t.reason)}` : ""}</p>;
  }
  const right = t.side === "put" ? "P" : "C";
  return (
    <>
      <p className="bt-trade-summary">
        {t.side === "put" ? "Put" : "Call"} credit spread · sold {formatStrike(t.short_strike)}{right}, bought{" "}
        {formatStrike(t.long_strike)}{right}
      </p>
      <dl className="bt-trade-costs">
        <div><dt>Entry credit</dt><dd>{price(t.entry_credit)}</dd></div>
        <div><dt>Exit debit</dt><dd>{price(t.exit_debit)}</dd></div>
        <div><dt>Exit</dt><dd>{qqqExitLabel(t.exit_method)}</dd></div>
      </dl>
      <p className="bt-trade-note">Credit and debit are per share for one spread.</p>
      {costs && <Costs t={t} />}
    </>
  );
}

function TradeDetail({ date, kind, state, underlying, reason }) {
  let body;
  if (reason) body = <p className="bt-trade-note">{reason}</p>;
  else if (state.error) body = <p className="bt-trade-note" role="alert">Could not load trade detail. {state.error}</p>;
  else if (!state.trades) body = <p className="bt-trade-note" role="status">Loading trade…</p>;
  else {
    const t = state.trades[date];
    if (!t) body = <p className="bt-trade-note">No trade detail is recorded for this day.</p>;
    else body = kind === "daily-backtest" ? <QqqTrade t={t} /> : <FlyTrade t={t} underlying={underlying} />;
  }
  return <div className="bt-trade" aria-label={`Trade on ${longDay.format(new Date(date + "T00:00:00Z"))}`}>{body}</div>;
}

export default function BacktestPnlTree({ strategyKey, report, years, months, firstYear, lastYear }) {
  // The option root this strategy trades: "xsp_iron_fly" → "XSP", "qqq_credit_spread" → "QQQ".
  const underlying = String(strategyKey || "").split("_")[0].toUpperCase();
  const [open, setOpen] = useState(() => new Set(years.length ? [`y${years[0].year}`] : []));
  const [trades, setTrades] = useState({ trades: null, error: "", requested: false });

  const toggle = (id) => setOpen((prev) => {
    const next = new Set(prev);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    return next;
  });
  const loadTrades = () => {
    if (trades.requested) return;
    setTrades({ trades: null, error: "", requested: true });
    api.backtestReportTrades(strategyKey, report.id)
      .then((d) => setTrades({ trades: d.trades, error: "", requested: true }))
      .catch((e) => setTrades({ trades: null, error: e.status === 404 ? "This server does not provide trade detail yet." : e.message, requested: false }));
  };

  return (
    <div className="table-scroll bt-tree-scroll" role="region" aria-label="P&L by year, month and day" tabIndex={0}>
      <table className="table bt-tree" aria-label="P&L by year, month and day">
        <thead>
          <tr>
            <th scope="col">Period</th>
            <th scope="col" className="num">Closed trades</th>
            <th scope="col" className="num">Net P&amp;L</th>
            <th scope="col" className="num">Win rate</th>
            <th scope="col" className="num">P&amp;L %</th>
            <th scope="col" className="num">Winning streak</th>
            <th scope="col" className="num">Losing streak</th>
          </tr>
        </thead>
        <tbody>
          {years.map((y) => {
            const yid = `y${y.year}`;
            const yOpen = open.has(yid);
            const partialStart = y.year === firstYear && report.start > y.year + "-01-01";
            const partialEnd = y.year === lastYear && report.end < y.year + "-12-31";
            const yMonths = months.filter((m) => Number(m.month.slice(0, 4)) === y.year);
            return (
              <Fragment key={yid}>
                <tr className="bt-tree-year">
                  <td>
                    <Toggle open={yOpen} onClick={() => toggle(yid)}>
                      <strong>{y.year}{partialEnd && " YTD"}</strong>
                    </Toggle>
                    {partialStart && <small>From {longDay.format(new Date(report.start + "T00:00:00Z"))}</small>}
                    {partialEnd && <small>Through {longDay.format(new Date(report.end + "T00:00:00Z"))}</small>}
                  </td>
                  <td className="num">{y.trades}</td>
                  <td className={`num ${tone(y.netPnl)}`}>{y.netPnl == null ? "Unresolved" : yearAmount.format(y.netPnl)}</td>
                  <td className="num" title={`${y.wins} wins in ${y.trades} closed trades`}>{y.winRatePct == null ? "—" : `${y.winRatePct.toFixed(2)}%`}</td>
                  <td className={`num ${tone(y.returnPct)}`}>{signedPercent(y.returnPct)}</td>
                  <td className="num">{y.winningStreak ?? "—"}</td>
                  <td className="num">{y.losingStreak ?? "—"}</td>
                </tr>
                {yOpen && yMonths.map((m) => {
                  const mid = `m${m.month}`;
                  const mOpen = open.has(mid);
                  return (
                    <Fragment key={mid}>
                      <tr className="bt-tree-month">
                        <td>
                          <Toggle open={mOpen} onClick={() => toggle(mid)}>
                            {monthName(m.month)}
                          </Toggle>
                        </td>
                        <td className="num">{m.trades}</td>
                        <td className={`num ${tone(m.netPnl)}`}>{m.netPnl == null ? "Unresolved" : signedUsd(m.netPnl)}</td>
                        <td className="num" title={`${m.wins} wins in ${m.trades} closed trades`}>{m.winRatePct == null ? "—" : `${m.winRatePct.toFixed(2)}%`}</td>
                        <td className={`num ${tone(m.returnPct)}`}>{signedPercent(m.returnPct)}</td>
                        <td className="num" />
                        <td className="num" />
                      </tr>
                      {mOpen && m.days.map((d) => {
                        const did = `d${d.date}`;
                        const dOpen = open.has(did);
                        return (
                          <Fragment key={did}>
                            <tr className="bt-tree-day">
                              <td>
                                <Toggle open={dOpen}
                                  onClick={() => { loadTrades(); toggle(did); }}>
                                  <time dateTime={d.date}>{dayName(d.date)}</time>
                                </Toggle>
                                {d.status !== "traded" && <small>{SESSION[d.status]}</small>}
                              </td>
                              <td className="num">{d.status === "traded" ? 1 : "—"}</td>
                              <td className={`num ${tone(d.pnl)}`}>{signedUsd(d.pnl)}</td>
                              <td className="num" />
                              <td className={`num ${tone(d.returnPct)}`}>{signedPercent(d.returnPct)}</td>
                              <td className="num" />
                              <td className="num" />
                            </tr>
                            {dOpen && (
                              <tr className="bt-tree-trade">
                                <td colSpan={COLS}>
                                  <TradeDetail date={d.date} kind={report.kind} state={trades} underlying={underlying}
                                    reason={d.status === "traded" ? null : report.skip_reasons?.[d.date] ?? null} />
                                </td>
                              </tr>
                            )}
                          </Fragment>
                        );
                      })}
                    </Fragment>
                  );
                })}
              </Fragment>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
