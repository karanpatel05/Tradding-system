import { useEffect, useMemo, useState } from "react";
import { api } from "../api.js";
import { anyFees, feesText, periodFeesText } from "./feesData.js";
import { breakdown, dayFigure, hasSplit, monthTotal, signedUsd, shortName, signedUsdWhole, strategiesIn, tellApart } from "./journalData.js";
import { NOT_BOOKED, hasUnbooked, openText, tradeStatus } from "./closedOutside.js";
import { PRICE_UNKNOWN, unpricedCount, unpricedNote } from "./unpriced.js";
import "./journal.css";

// A trade price to the cent (up to 4 places for sub-cent fills), never a float artifact
// like 1.5799999999999998.
const price = (n) => (Number.isFinite(n) ? n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4, useGrouping: false }) : "—");

// "excludes 1 trade, …" → "Excludes 1 trade, …."
const sentence = (text) => text.replace(/^./, (c) => c.toUpperCase()) + ".";

const iso = (d) =>
  `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;

// One month-grid day: the total (or the filtered strategy's figure) and, for All, a
// compact per-strategy line. History only.
export function DayCell({ day, dateStr, row, filter = "all", selected = false, loading = false, onSelect }) {
  const fig = dayFigure(row, filter);
  const pnl = fig?.pnl ?? null;
  const note = unpricedNote(fig?.unpriced, pnl !== null);
  const lines = filter === "all" ? breakdown(row) : [];
  const cls = !fig || pnl === null ? "" : pnl > 0 ? "pos" : pnl < 0 ? "neg" : "flat";
  return (
    <button
      className={`cal-cell ${cls} ${row ? "has-data" : ""} ${fig?.provisional ? "provisional" : ""}`}
      disabled={!row || loading}
      aria-label={`${dateStr}${row ? `, ${row.trade_count} trades` : ", no trades"}${fig?.provisional ? ", provisional" : ""}${note ? `, ${note}` : ""}`}
      title={[fig?.provisional && "Includes a provisional result (spread held to expiry), confirmed when the broker settles it", note].filter(Boolean).join("\n") || undefined}
      aria-pressed={selected}
      onClick={() => row && onSelect?.(dateStr)}
    >
      <div className="cal-day">{day}</div>
      {row && (
        <>
          {fig ? (
            <div className="cal-pnl">{signedUsdWhole(pnl)}{fig.provisional && <small className="cal-prov"> prov.</small>}</div>
          ) : (
            <div className="cal-pnl muted">—</div>
          )}
          {note && <div className="cal-unpriced">{pnl === null ? PRICE_UNKNOWN : `excl. ${fig.unpriced}, ${PRICE_UNKNOWN}`}</div>}
          {lines.length > 0 && (
            <div className="cal-split" title={lines.map((l) => `${l.name}: ${signedUsd(l.pnl)}${l.provisional ? " (provisional)" : ""}${l.unpriced ? ` (${unpricedNote(l.unpriced, l.pnl !== null)})` : ""}`).join("\n")}>
              {lines.map((l) => (
                <span key={l.key} className="cal-split-row">
                  {l.label} <span className={l.pnl > 0 ? "pos" : l.pnl < 0 ? "neg" : ""}>{signedUsdWhole(l.pnl)}</span>
                  {l.provisional && <small className="cal-prov"> prov.</small>}
                </span>
              ))}
            </div>
          )}
          <div className="cal-trades">
            {row.trade_count} trades
            {openText(row) && <span className="cal-open"> · {openText(row)}</span>}
          </div>
        </>
      )}
    </button>
  );
}

// The selected day's P&L by strategy, net of fees, settled or provisional.
export function StrategyBreakdown({ detail }) {
  const rows = breakdown(detail);
  if (!rows.length) return null;
  return (
    <>
      <h4>By strategy</h4>
      <table className="table journal-by-strategy">
        <thead>
          <tr><th>Strategy</th><th className="num">P&L (net of fees)</th>{anyFees(rows) && <th className="num">Fees</th>}<th>Status</th></tr>
        </thead>
        <tbody>
          {rows.map((b) => (
            <tr key={b.key}>
              <td>{b.name}</td>
              <td className={`num ${b.pnl > 0 ? "pos" : b.pnl < 0 ? "neg" : ""}`}>
                {signedUsd(b.pnl)}
                {b.unpriced && <small className="unpriced-note">{unpricedNote(b.unpriced, b.pnl !== null)}</small>}
              </td>
              {anyFees(rows) && <td className="num">{Number.isFinite(b.fees) ? feesText(b.fees, b.fees_status) : "—"}</td>}
              <td>{b.provisional ? <span className="cal-prov">Provisional</span> : <span className="muted">{detail.trades?.some((t) => t.strategy_key === b.key && tradeStatus(t, detail) === NOT_BOOKED) ? "Not booked" : "Settled"}</span>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

export default function CalendarTab() {
  const [month, setMonth] = useState(() => {
    const d = new Date();
    return new Date(d.getFullYear(), d.getMonth(), 1);
  });
  const [days, setDays] = useState({});
  const [selected, setSelected] = useState(null);
  const [detail, setDetail] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(true);
  const [detailError, setDetailError] = useState(null);
  // "all" or a strategy key: switches the day cells and the month total.
  const [filter, setFilter] = useState("all");

  const range = useMemo(() => {
    const start = new Date(month.getFullYear(), month.getMonth(), 1);
    const end = new Date(month.getFullYear(), month.getMonth() + 1, 0);
    return { start: iso(start), end: iso(end) };
  }, [month]);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    setError(null);
    setSelected(null);
    setDetail(null);
    api
      .calendar(range.start, range.end)
      .then((d) => {
        if (!alive) return;
        const map = {};
        (d.days || []).forEach((row) => (map[row.date] = row));
        setDays(map);
      })
      .catch((e) => {
        if (alive) {
          setDays({});
          setError(e.message);
        }
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [range.start, range.end]);

  useEffect(() => {
    let alive = true;
    setDetail(null);
    setDetailError(null);
    if (selected)
      api
        .dayDetail(selected)
        .then((d) => {
          if (alive) setDetail(d);
        })
        .catch((e) => {
          if (alive) setDetailError(e.message);
        });
    return () => {
      alive = false;
    };
  }, [selected]);

  const firstDow = month.getDay();
  const daysInMonth = new Date(
    month.getFullYear(),
    month.getMonth() + 1,
    0,
  ).getDate();
  const cells = [];
  for (let i = 0; i < firstDow; i++) cells.push(null);
  for (let d = 1; d <= daysInMonth; d++) cells.push(d);

  const monthLabel = month.toLocaleString(undefined, {
    month: "long",
    year: "numeric",
  });
  const shift = (n) =>
    setMonth(new Date(month.getFullYear(), month.getMonth() + n, 1));
  const rows = Object.values(days);
  const split = hasSplit(rows);
  const options = strategiesIn(rows);
  // A filter for a strategy that has no days this month falls back to All.
  const active = filter !== "all" && options.some((o) => o.key === filter) ? filter : "all";
  const total = monthTotal(rows, active);
  const activeLabel = active === "all" ? "All strategies" : options.find((o) => o.key === active)?.label;

  return (
    <div className="calendar-tab">
      <div className="page-head">
        <div>
          <h1>Journal</h1>
          <p className="page-description">
            Review the session behind the numbers.
          </p>
        </div>
        <div className="row gap center">
          <button
            className="btn ghost"
            aria-label="Previous month"
            onClick={() => shift(-1)}
          >
            ‹
          </button>
          <span className="month-label">{monthLabel}</span>
          <button
            className="btn ghost"
            aria-label="Next month"
            onClick={() => shift(1)}
          >
            ›
          </button>
        </div>
      </div>

      {error && (
        <div className="banner error" role="alert">
          Could not load journal: {error}
        </div>
      )}
      <div className="journal-toolbar">
        <div className="journal-month-total">
          <span className="muted small">{monthLabel} · {activeLabel}</span>
          <b className={total.pnl > 0 ? "pos" : total.pnl < 0 ? "neg" : ""}>{loading ? "…" : signedUsd(total.pnl)}</b>
          {total.provisional && <small className="cal-prov"> prov.</small>}
          <span className="muted small"> · realized, net of fees</span>
          {!loading && total.unpriced && <span className="unpriced-inline"> · {unpricedNote(total.unpriced, total.pnl !== null)}</span>}
        </div>
        {split ? (
          <label className="journal-filter">
            <span className="muted small">Strategy</span>
            <select value={active} onChange={(e) => setFilter(e.target.value)}>
              <option value="all">All strategies</option>
              {options.map((o) => <option key={o.key} value={o.key}>{o.label}</option>)}
            </select>
          </label>
        ) : (
          !loading && rows.length > 0 && <span className="muted small">Per-strategy split not available from this server.</span>
        )}
      </div>
      <div className="journal-workspace">
        <section className="card journal-calendar">
          {loading && (
            <div className="muted small" role="status">
              Loading journal…
            </div>
          )}
          <div className="calendar-grid">
            {["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"].map((d) => (
              <div className="cal-dow" key={d}>
                {d}
              </div>
            ))}
            {cells.map((d, i) => {
              if (!d) return <div key={i} className="cal-cell empty" />;
              const dateStr = iso(new Date(month.getFullYear(), month.getMonth(), d));
              return (
                <DayCell key={i} day={d} dateStr={dateStr} row={days[dateStr]} filter={active}
                  selected={selected === dateStr} loading={loading} onSelect={setSelected} />
              );
            })}
          </div>
        </section>
        {!selected && (
          <section className="card journal-prompt">
            <h2>Session review</h2>
            <p className="muted">
              Select a trading day to inspect its P&L, positions and activity
              log.
            </p>
          </section>
        )}
        {selected && !detail && (
          <section className="card" role="status">
            {detailError
              ? `Could not load session: ${detailError}`
              : "Loading session…"}
          </section>
        )}

        {selected && detail && (
          <div className="card day-detail">
            <div className="row between center">
              <h2>{selected}</h2>
              <button
                className="btn ghost"
                onClick={() => {
                  setSelected(null);
                  setDetail(null);
                }}
              >
                ✕
              </button>
            </div>
            <div
              className={`big-pnl ${detail.realized_pnl == null ? "" : detail.realized_pnl >= 0 ? "pos" : "neg"}`}
            >
              {signedUsd(detail.realized_pnl)}
            </div>
            {unpricedCount(detail) > 0 && (
              <p className="cal-prov-note">
                {sentence(unpricedNote(unpricedCount(detail), detail.realized_pnl != null))} {hasUnbooked(detail)
                  ? "It fills in once the trade is booked. If it stays like this, check Alpaca." : "It fills in once the broker's fill price is read."}
              </p>
            )}
            {periodFeesText(detail.fees, detail.gross, detail.fees_status, signedUsd) && (
              <p className="muted small" aria-label="Fees for the day">
                {periodFeesText(detail.fees, detail.gross, detail.fees_status, signedUsd)} (net of fees above)
              </p>
            )}
            {detail.pnl_status === "provisional" && (
              <p className="cal-prov-note">
                Provisional: includes{" "}
                {Number.isFinite(detail.provisional_pnl)
                  ? `${signedUsd(detail.provisional_pnl)} `
                  : ""}
                from a spread held to expiry, awaiting the broker&apos;s records. Replaced by the
                confirmed figure once the broker settles it.
              </p>
            )}
            <StrategyBreakdown detail={detail} />
            <h4>Trades ({detail.trades.length})</h4>
            {detail.trades.length === 0 ? (
              <div className="muted">No trades.</div>
            ) : (
              <table className="table">
                <thead>
                  <tr>
                    {tellApart(detail.trades) && <th>Strategy</th>}
                    <th>Symbol</th>
                    <th>Side</th>
                    <th>Qty</th>
                    <th>Entry</th>
                    <th>Exit</th>
                    <th>P&L</th>
                    {anyFees(detail.trades) && <th>Fees</th>}
                    <th>Return</th>
                    <th>Status</th>
                  </tr>
                </thead>
                <tbody>
                  {detail.trades.map((t) => (
                    <tr key={t.id}>
                      {tellApart(detail.trades) && <td><b>{t.strategy_key ? shortName(t.strategy_key) : "—"}</b></td>}
                      <td>{t.symbol}</td>
                      <td>{t.side}</td>
                      <td>{t.quantity}</td>
                      <td>{price(t.entry_price)}</td>
                      <td>{t.price_unknown && t.exit_price == null ? PRICE_UNKNOWN : price(t.exit_price)}</td>
                      <td
                        className={
                          t.pnl == null ? "" : t.pnl >= 0 ? "pos" : "neg"
                        }
                      >
                        {t.price_unknown && t.pnl == null ? PRICE_UNKNOWN : signedUsd(t.pnl)}
                      </td>
                      {anyFees(detail.trades) && <td>{Number.isFinite(t.fees) ? feesText(t.fees, t.fees_status) : "—"}</td>}
                      <td>
                        {t.return_pct != null
                          ? `${(t.return_pct * 100).toFixed(2)}%`
                          : "—"}
                      </td>
                      <td>
                        <span
                          className={`pill tiny ${tradeStatus(t, detail) === "open" ? "live" : "idle"}`}
                        >
                          {tradeStatus(t, detail)}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            <h4>Options ({(detail.option_trades || []).length})</h4>
            {(detail.option_trades || []).length === 0 ? (
              <div className="muted">No option trades.</div>
            ) : (
              <table className="table">
                <thead>
                  <tr>
                    <th>Underlying</th>
                    <th>Source</th>
                    <th>Contracts</th>
                    <th>P&L</th>
                    {anyFees(detail.option_trades) && <th>Fees</th>}
                    <th>Status</th>
                  </tr>
                </thead>
                <tbody>
                  {detail.option_trades.map((o, i) => (
                    <tr key={i}>
                      <td>{o.underlying}</td>
                      <td className="muted small">
                        {o.source === "triple_calendar"
                          ? "Triple Calendar"
                          : "Builder"}
                      </td>
                      <td className="num">{o.contracts}</td>
                      <td
                        className={
                          o.pnl == null ? "" : o.pnl >= 0 ? "pos" : "neg"
                        }
                      >
                        {o.price_unknown && o.pnl == null ? PRICE_UNKNOWN : signedUsd(o.pnl)}
                      </td>
                      {anyFees(detail.option_trades) && <td>{Number.isFinite(o.fees) ? feesText(o.fees, o.fees_status) : "—"}</td>}
                      <td>
                        <span
                          className={`pill tiny ${o.status === "open" ? "live" : "idle"}`}
                        >
                          {o.status}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            <h4>Log ({detail.logs.length})</h4>
            <div className="log-list">
              {detail.logs.map((l) => (
                <div className="log-line" key={l.id}>
                  <span className="muted small">{l.ts?.slice(11, 19)}</span>
                  <span className={`pill tiny ${l.category}`}>
                    {l.category}
                  </span>
                  <span>{l.message}</span>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
