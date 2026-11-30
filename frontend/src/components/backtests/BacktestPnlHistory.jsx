import { useState } from "react";
import { signedPercent, signedUsd, tone } from "../strategyUi.jsx";
import "./backtestPnlHistory.css";

const monthFormat = new Intl.DateTimeFormat("en-US", { month: "long", year: "numeric", timeZone: "UTC" });
const dayFormat = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const monthLabel = (month) => monthFormat.format(new Date(month + "-01T00:00:00Z"));
const dayLabel = (date) => dayFormat.format(new Date(date + "T00:00:00Z"));
const sessionLabels = {
  traded: "Closed trade",
  missing: "Missing data",
  skipped: "Rule skip",
  unresolved: "Unresolved exit",
};

function MonthlyPerformance({ months }) {
  return (
    <section className="bt-monthly">
      <div className="bt-pnl-head">
        <h3>Monthly P&amp;L</h3>
        <span>{months.length} {months.length === 1 ? "month" : "months"}</span>
      </div>
      <div className="bt-pnl-scroll" tabIndex={0} role="region" aria-label="Monthly history">
        <table className="table" aria-label="Monthly P&L">
          <thead>
            <tr>
              <th scope="col">Month</th>
              <th scope="col" className="num">Closed trades</th>
              <th scope="col" className="num">Net P&amp;L</th>
              <th scope="col" className="num">Win rate</th>
              <th scope="col" className="num">P&amp;L %</th>
            </tr>
          </thead>
          <tbody>
            {months.map(({ month, trades, wins, netPnl, winRatePct, returnPct }) => (
              <tr key={month}>
                <td><time dateTime={month}>{monthLabel(month)}</time></td>
                <td className="num">{trades}</td>
                <td className={`num ${tone(netPnl)}`}>{netPnl == null ? "Unresolved" : signedUsd(netPnl)}</td>
                <td className="num" title={`${wins} wins in ${trades} closed trades`}>{winRatePct == null ? "—" : `${winRatePct.toFixed(2)}%`}</td>
                <td className={`num ${tone(returnPct)}`}>{signedPercent(returnPct)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="bt-monthly-note">Win rate is the share of closed trades with a net profit. Monthly P&amp;L % uses the strategy’s fixed initial equity.</p>
    </section>
  );
}

export default function BacktestPnlHistory({ months }) {
  const [selectedMonth, setSelectedMonth] = useState("");
  const selected = months.find((entry) => entry.month === selectedMonth) ?? months[0];
  if (!selected) return <p className="bt-status">No daily or monthly P&amp;L is available for this backtest.</p>;

  return (
    <div className="bt-pnl-history">
      <MonthlyPerformance months={months} />
      <section>
        <div className="bt-pnl-head">
          <h3>Daily P&amp;L</h3>
          <label className="bt-pnl-month">
            Month
            <select value={selected.month} onChange={(event) => setSelectedMonth(event.target.value)}>
              {months.map(({ month }) => <option key={month} value={month}>{monthLabel(month)}</option>)}
            </select>
          </label>
        </div>
        <div key={selected.month} className="bt-pnl-scroll" tabIndex={0} role="region" aria-label={`Daily history for ${monthLabel(selected.month)}`}>
          <table className="table" aria-label="Daily P&L">
            <thead>
              <tr>
                <th scope="col">Date</th>
                <th scope="col">Session</th>
                <th scope="col" className="num">Net P&amp;L</th>
                <th scope="col" className="num">P&amp;L %</th>
              </tr>
            </thead>
            <tbody>
              {selected.days.map(({ date, status, pnl, returnPct }) => (
                <tr key={date}>
                  <td><time dateTime={date}>{dayLabel(date)}</time></td>
                  <td>{sessionLabels[status]}</td>
                  <td className={`num ${tone(pnl)}`}>{signedUsd(pnl)}</td>
                  <td className={`num ${tone(returnPct)}`}>{signedPercent(returnPct)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}
