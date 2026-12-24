import { useEffect, useState } from "react";
import { api } from "../api.js";
import { unitsText } from "./strategyData.js";
import { fundFor, sizedPosition } from "./allocationSizing.js";
import { usd } from "./strategyUi.jsx";
import { useAccountMode } from "../hooks/useAccountMode.js";
import { brokerLabel, needsRealMoneyCare, realMoneyWarning } from "./accountMode.js";

const ET = "America/New_York";
const etTime = (iso) =>
  iso ? new Date(iso).toLocaleTimeString("en-US", { timeZone: ET, hour: "2-digit", minute: "2-digit", hour12: false }) : "";
const etWhen = (iso) =>
  iso
    ? new Date(iso).toLocaleString("en-US", {
        timeZone: ET, weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false,
      }) + " ET"
    : "";

// Split-bar colours: the first strategy carries the accent, the rest step through neutrals.
const SEGMENTS = ["#a5b4fc", "#71717a", "#3f3f46", "#52525b"];

// The live cap for a row, when the server sends one (null = none or unknown).
const capOf = (row) => (Number.isInteger(row?.cap) ? row.cap : null);

// "1 spread (min. rule)" / "3 flies · capped at 1": the sized position and why.
function PositionText({ sized, row }) {
  const { units, minRule, capped } = sized;
  const title = [
    minRule ? `The fund is below one ${row.unit} ($${row.per_unit.toLocaleString("en-US")}): the minimum rule sizes 1` : null,
    minRule ? `1 ${row.unit} if the fund covers one ${row.unit}'s max loss (else 0)` : null,
    capped ? `Capped by the live cap (${capOf(row)})` : null,
  ].filter(Boolean).join(". ");
  return (
    <span title={title || undefined}>
      {unitsText(units, row.unit)}
      {minRule && <small className="alloc-note"> min. rule, if max loss covered</small>}
      {capped && <small className="alloc-note"> · capped at {capOf(row)}</small>}
    </span>
  );
}

export default function AllocationTab() {
  const [data, setData] = useState(null);
  const [draft, setDraft] = useState({}); // key -> text in the percent field
  const [error, setError] = useState(null);
  const [saveError, setSaveError] = useState(null);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);
  // Unless the server says paper, the split may size real-money trades: Save asks once more.
  const mode = useAccountMode();
  const [confirmLive, setConfirmLive] = useState(false);

  const load = () =>
    api
      .allocation()
      .then((d) => {
        setData(d);
        setDraft(Object.fromEntries(d.strategies.map((s) => [s.key, String(s.percent)])));
        setError(null);
      })
      .catch((e) => setError(e.message));
  useEffect(() => {
    load();
  }, []);

  if (!data) {
    return (
      <div className="strategies-tab">
        <header className="strat-head"><div><h1>Allocation</h1></div></header>
        {error ? <p className="banner error" role="alert">{error}</p> : <p className="muted">Loading…</p>}
      </div>
    );
  }

  const rows = data.strategies;
  const percentOf = (key) => (draft[key] === "" || draft[key] === undefined ? NaN : Number(draft[key]));
  const total = rows.reduce((sum, s) => sum + (Number.isFinite(percentOf(s.key)) ? percentOf(s.key) : 0), 0);
  const inRange = rows.every((s) => percentOf(s.key) >= 0 && percentOf(s.key) <= 100);
  const totalOk = inRange && Math.abs(total - 100) <= 0.01;
  const today = data.today;
  const dirty = rows.some((s) => percentOf(s.key) !== s.percent);

  async function save() {
    setBusy(true);
    setSaveError(null);
    setSaved(false);
    try {
      await api.saveAllocation(Object.fromEntries(rows.map((s) => [s.key, percentOf(s.key)])));
      await load();
      setSaved(true);
    } catch (e) {
      setSaveError(e.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="strategies-tab alloc-tab">
      <header className="strat-head">
        <div>
          <h1>Allocation</h1>
          <p className="strat-lede">How the account equity is split between strategies</p>
        </div>
      </header>

      <dl className="strat-figures alloc-figures">
        <div>
          <dt>Account equity</dt>
          <dd>{data.equity_available ? usd(data.equity) : "—"}{data.equity_available && <small>live</small>}</dd>
          <p>{data.equity_available ? `${brokerLabel(mode)} net liquidation` : "Alpaca equity unavailable"}</p>
        </div>
        <div>
          <dt>{today ? "Today's snapshot" : "Next snapshot"}</dt>
          <dd>{today ? usd(today.equity) : etWhen(data.next_snapshot_at).replace(/ ET$/, "") || "—"}</dd>
          <p>{today ? `Frozen at ${etTime(today.taken_at)} ET; today's sizes come from it` : "Taken at 09:30 ET each trading day"}</p>
        </div>
      </dl>

      <section className="card alloc-split" aria-label="Split of account equity">
        <div className="alloc-split-head">
          <h2>Split</h2>
          <span>{data.equity_available ? "At live equity" : today ? "At today's snapshot equity" : "Percentages only"}</span>
        </div>
        <div className="alloc-bar" role="img"
          aria-label={rows.map((s) => `${s.name} ${Number.isFinite(percentOf(s.key)) ? percentOf(s.key) : 0}%`).join(", ")}>
          {rows.map((s, i) => (
            <i key={s.key} style={{ width: `${Math.max(0, Math.min(100, percentOf(s.key) || 0))}%`, "--seg": SEGMENTS[i % SEGMENTS.length] }} />
          ))}
        </div>
        <dl className="alloc-legend">
          {rows.map((s, i) => {
            const pct = percentOf(s.key);
            const base = data.equity_available ? data.equity : today?.equity;
            const fund = base != null && Number.isFinite(pct) ? fundFor(base, pct) : null;
            return (
              <div key={s.key} style={{ "--seg": SEGMENTS[i % SEGMENTS.length] }}>
                <i aria-hidden="true" />
                <dt>{s.name}</dt>
                <dd>
                  {Number.isFinite(pct) ? `${pct}%` : "—"}
                  {fund != null && <> · {usd(fund)} · <PositionText sized={sizedPosition(fund, s.per_unit, capOf(s))} row={s} /></>}
                </dd>
              </div>
            );
          })}
        </dl>
      </section>

      <section className="card alloc-card" aria-label="Fund allocation">

        <div className="table-scroll">
        <table className="table alloc-table">
          <thead>
            <tr>
              <th>Strategy</th>
              <th className="num">Percent</th>
              <th className="num">Fund now</th>
              <th className="num">Position now</th>
              {today && <th className="num">Today's fund</th>}
              {today && (
                <th className="num" title="Today's snapshot, limited by the cap as it is now; a cap changed after today's entry was sized applies from the next entry">
                  {rows.some((r) => capOf(r) != null) ? "Today's position (current cap)" : "Today's position"}
                </th>
              )}
            </tr>
          </thead>
          <tbody>
            {rows.map((s) => {
              const pct = percentOf(s.key);
              const fund = data.equity_available && Number.isFinite(pct) ? fundFor(data.equity, pct) : null;
              const frozen = today?.allocations?.[s.key];
              return (
                <tr key={s.key}>
                  <td>{s.name}</td>
                  <td className="num">
                    <label className="alloc-input">
                      <span className="sr-only">{s.name} percent</span>
                      <input
                        type="number"
                        inputMode="decimal"
                        min="0"
                        max="100"
                        step="0.5"
                        value={draft[s.key] ?? ""}
                        onChange={(e) => {
                          setSaved(false);
                          setDraft({ ...draft, [s.key]: e.target.value });
                        }}
                      />
                      <span aria-hidden="true">%</span>
                    </label>
                  </td>
                  <td className="num">{fund != null ? usd(fund) : "—"}</td>
                  <td className="num">{fund != null ? <PositionText sized={sizedPosition(fund, s.per_unit, capOf(s))} row={s} /> : "—"}</td>
                  {today && <td className="num">{frozen ? usd(frozen.fund) : "—"}</td>}
                  {today && <td className="num">{frozen ? (
                    <PositionText row={{ ...s, unit: frozen.unit, per_unit: frozen.per_unit ?? s.per_unit }} sized={{
                      units: capOf(s) != null ? Math.min(frozen.position, capOf(s)) : frozen.position,
                      minRule: frozen.min_rule === true && frozen.position > 0,
                      capped: capOf(s) != null && capOf(s) < frozen.position,
                    }} />
                  ) : "—"}</td>}
                </tr>
              );
            })}
          </tbody>
        </table>
        </div>

        <div className="alloc-foot">
          <div className="alloc-total">
            <b className={"num" + (totalOk ? "" : " neg")}>Total {Math.round(total * 100) / 100}%</b>
            {!totalOk && <span className="neg small" role="alert">Must total 100%</span>}
            {!data.saved && <span className="pill idle">Default 50/50 {"—"} not saved yet</span>}
          </div>
          {confirmLive ? (
            <span className="strat-confirm">
              <span className="real-money">{realMoneyWarning(mode, "change how the live account's equity is split between strategies")}</span>
              <button className="btn danger" disabled={!totalOk || busy} onClick={() => { setConfirmLive(false); save(); }}>
                {busy ? "Saving…" : "Confirm save (real money)"}
              </button>
              <button className="btn ghost" disabled={busy} onClick={() => setConfirmLive(false)}>Cancel</button>
            </span>
          ) : (
            <button className={"btn" + (totalOk && (dirty || !data.saved) ? " primary" : "")} disabled={!totalOk || busy}
              onClick={() => (needsRealMoneyCare(mode) ? setConfirmLive(true) : save())}>
              {busy ? "Saving…" : "Save"}
            </button>
          )}
        </div>
        {saveError && <p className="banner error" role="alert">{saveError}</p>}
        {saved && <p className="muted small" role="status">Saved. Applies from the next snapshot.</p>}
        {error && <p className="banner error" role="alert">{error}</p>}
        <p className="strat-caption">Changes apply from the next trading morning's 09:30 snapshot.</p>
      </section>
    </div>
  );
}
