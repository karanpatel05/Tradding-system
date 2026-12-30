import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { useStrategyRisk } from "../hooks/useStrategies.js";
import BacktestResults from "./backtests/BacktestResults.jsx";
import StrategyPnl from "./StrategyPnl.jsx";
import BackToStrategies from "./BackToStrategies.jsx";
import { BacktestFull, Badge, Missing } from "./onepage/Backtest.jsx";
import { backtestFor } from "./comparison/appStrategies.js";
import {
  usd,
  signedUsd,
  pct,
  tone,
  humanize,
  hasPerformanceOverview,
  isOptions,
  canToggle,
  strategyStatus,
  StatusMark,
} from "./strategyUi.jsx";
import { fundSizing, heldToExpiry, periodFigure, realRecord, riskFigures, unitsText } from "./strategyData.js";
import CapEditor from "./CapEditor.jsx";
import { PartBoundary } from "./ErrorBoundary.jsx";
import PauseNotice from "./PauseNotice.jsx";
import { usePauseWaiting, useShown } from "../hooks/usePauseNotices.js";
import { dropNotice, pauseStrategy, within } from "./pauseNotice.js";
import { useRangeEdge } from "../hooks/useRangeEdge.js";
import { BOTH_KEY, LIMIT_WARNING, NO_ROOM, RANGE_EDGE_KEY, movedText, pairView, priceRecordText, switchNote } from "./rangeEdge.js";
import { anyFees, feesText, sessionFees } from "./feesData.js";
import StrategySwitch from "./StrategySwitch.jsx";
import { basisText, closePosition } from "./strategySwitch.js";
import { useAccountMode } from "../hooks/useAccountMode.js";
import { brokerLabel, needsRealMoneyCare, realMoneyWarning } from "./accountMode.js";
import "./strategies-redesign.css";
import { closedOutside, closedOutsideText } from "./closedOutside.js";

// The session date as Overview shows it ("Tue, Dec 23"), from the server's session_date.
const sessionLabel = (iso) =>
  iso ? new Date(iso + "T12:00:00Z").toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" }) : null;
const dayLabel = (iso) => (iso ? new Date(iso + "T12:00:00Z").toLocaleDateString("en-US", { month: "short", day: "numeric", timeZone: "UTC" }) : "—");
const SESSION_TONE = { closed: "", open: "live", entering: "live", missed: "warn", skipped: "", failed: "bad", rejected: "bad", abandoned: "bad", interrupted: "bad",
  error: "bad", expiry_pending: "warn", settled: "", shares_open: "bad" };
// A session's outcome word: a QQQ day held to expiry reads as such, not as "Expiry pending".
const outcomeLabel = (row) => {
  const h = heldToExpiry(row);
  if (h) return h.settled ? "Settled at expiry" : "Held to expiry";
  return humanize(row.status);
};

function fmt(v) {
  return v === null || v === undefined || v === "" ? "—" : String(v);
}

const NO_BACKTESTS = { data: null, error: null };

// One page, in this order. `initialView` is the part to open at; older callers and addresses
// pass "overview" or "backtests".
export const partOf = (view) => (view === "backtests" || view === "performance" ? view : "rules");
// The older QQQ and XSP backtests with their own prices and costs, below the published one.
// Off: the page shows one backtest figure per day. The user decides (asked 2026-12-29).
const SHOW_OLDER_BACKTEST = false;

export default function StrategyDetail({ keyName, summary, record, sessionDate = null, onBack, initialView = "rules", onOpenAllocation, onOpenPositions, focusCap = false, backtests = NO_BACKTESTS }) {
  const [detail, setDetail] = useState(null);
  const part = focusCap ? "rules" : partOf(initialView);
  const page = useRef(null);
  const [sessions, setSessions] = useState(null);
  const [alloc, setAlloc] = useState("");
  const [msg, setMsg] = useState(null);
  const [loadError, setLoadError] = useState(null);
  const [busy, setBusy] = useState(false);
  const risk = useStrategyRisk([keyName])[keyName];
  const [capSaved, setCapSaved] = useState(0);
  const edge = useRangeEdge(keyName, capSaved);

  const load = (active = () => true) =>
    api
      .strategy(keyName)
      .then((d) => {
        if (!active()) return;
        setDetail(d);
        setLoadError(null);
      })
      .catch((e) => { if (active()) setLoadError(e.message); });
  useEffect(() => {
    let alive = true;
    load(() => alive);
    return () => { alive = false; };
  }, [keyName]);

  const ready = detail?.overview?.ready;

  // Opened at its results or its backtest: go there once the page is drawn, and again when
  // the parts above it have their data.
  const [pnlRead, setPnlRead] = useState(false);
  const filled = `${sessions !== null} ${pnlRead} ${Boolean(backtests.data || backtests.error)}`;
  const moved = useRef(false); // the user scrolled or pressed something: the page stays where it is
  useEffect(() => {
    const seen = () => { moved.current = true; };
    const events = ["wheel", "touchmove", "keydown", "pointerdown"];
    events.forEach((e) => window.addEventListener(e, seen, { passive: true }));
    return () => events.forEach((e) => window.removeEventListener(e, seen));
  }, []);
  useEffect(() => {
    if (ready && !moved.current && part !== "rules") page.current?.querySelector(`[data-part="${part}"]`)?.scrollIntoView();
  }, [ready, part, filled]);

  // ?strategy=key (or ?backtest=key when it was opened at the backtest) in the URL.
  useEffect(() => {
    const url = new URL(window.location.href);
    const param = part === "backtests" ? "backtest" : "strategy";
    url.searchParams.delete(param === "strategy" ? "backtest" : "strategy");
    url.searchParams.set(param, keyName);
    window.history.replaceState(window.history.state, "", url);
    return () => {
      const current = new URL(window.location.href);
      if (current.searchParams.get(param) === keyName) {
        current.searchParams.delete(param);
        window.history.replaceState(window.history.state, "", current);
      }
    };
  }, [keyName, part]);

  useEffect(() => {
    let alive = true;
    if (ready) {
      api
        .strategySessions(keyName)
        .then((d) => alive && setSessions(d?.sessions || []))
        .catch(() => alive && setSessions([]));
    }
    return () => {
      alive = false;
    };
  }, [ready, keyName]);

  const shown = useShown(detail && { key: keyName, name: detail.overview.name, ready: detail.overview.ready, running: detail.running, status: detail.status,
    archived: Boolean(detail.archived), external_runner: detail.external_runner, activation_blocked: detail.activation_blocked, controls: detail.controls });

  const pausing = usePauseWaiting(keyName);

  // Runs an action and reloads. A text it returns is shown as a warning.
  const act = async (fn) => {
    setMsg(null);
    setBusy(true);
    try {
      const note = await fn();
      if (typeof note === "string") setMsg({ tone: "warn", text: note });
      await within(load(), 5000).catch(() => {});
    } catch (err) {
      setMsg({ tone: "error", text: err.message });
    } finally {
      setBusy(false);
    }
  };

  if (!detail)
    return (
      <div className="strategy-detail">
        <BackToStrategies onBack={onBack} />
        <div className={loadError ? "banner error" : "empty"} role="status">
          {loadError ? `Could not load strategy: ${loadError}` : "Loading strategy…"}
        </div>
      </div>
    );

  const ov = detail.overview;
  const archived = Boolean(detail.archived);
  const s = shown;
  const meta = [summary?.category, summary?.universe?.join(", "), summary?.execution].filter(Boolean);
  const k = riskFigures(risk);
  const r = realRecord(record);
  const month = periodFigure(summary, "month"), year = periodFigure(summary, "year");
  const published = backtests.data?.status === "published" ? backtestFor(backtests.data.strategies, keyName) : null;

  return (
    <div className="strategy-detail" ref={page}>
      <BackToStrategies onBack={onBack} />
      <header className="sd-head">
        <div className="sd-title">
          {sessionLabel(sessionDate) && <span className="strat-eyebrow"><i aria-hidden="true" />{sessionLabel(sessionDate)} · New York session</span>}
          <h1>{ov.name}</h1>
          {meta.length > 0 && <p className="sd-meta">{meta.join(" · ")}</p>}
        </div>
        <div className="sd-head-actions">
          <StatusMark s={s} />
          {ready && !detail.external_runner && !archived && (
            <StrategySwitch
              s={s}
              busy={busy || pausing}
              note={switchNote(s, edge.pair)}
              onTurnOn={() => act(() => api.activate(keyName).then(() => dropNotice(keyName)))}
              onTurnOff={() => act(() => pauseStrategy(keyName, api.stop))}
            />
          )}
        </div>
      </header>
      {ready && ov.description && <p className="sd-lede">{ov.description}</p>}
      <PauseNotice keyName={keyName} s={detail} />
      {closedOutsideText(detail.session, detail.holdings?.open_legs) && <p className={closedOutside(detail.session) === "waiting" && detail.holdings?.open_legs > 0 ? "re-warn" : "muted small"} role="status">{closedOutsideText(detail.session, detail.holdings?.open_legs)}</p>}
      {detail.holdings?.open_legs > 0 && closedOutside(detail.session) !== "waiting" && <p className="muted small">{closePosition(detail)}</p>}
      {msg && <div className={"banner " + msg.tone} role="alert">{msg.text}</div>}
      {ready && !canToggle(s) && !detail.external_runner && strategyStatus(s).title && <p className="muted small">{strategyStatus(s).title}</p>}

      {movedText(detail.session) && <p className="muted small">Today: {movedText(detail.session)}</p>}
      {!detail.running && priceRecordText(detail.price_record) && <p className="muted small">{priceRecordText(detail.price_record)}</p>}

      {!ready ? (
        <section className="card sd-soon">
          <h2>Coming soon</h2>
          <p className="muted">
            The rules for this strategy are not implemented yet. The overview and backtest appear here, and activation and allocation unlock, once
            they are.
          </p>
        </section>
      ) : (
        <>
            <div className={archived ? "sd-archive" : "sd-grid"}>
              <div className="sd-main">
                <section className="card sd-rules" aria-label="How it trades">
                  <h2>How it trades</h2>
                  <dl className="sd-logic">
                    <div><dt>Entry</dt><dd>{fmt(ov.entry_logic)}</dd></div>
                    <div><dt>Exit</dt><dd>{fmt(ov.exit_logic)}</dd></div>
                    <div><dt>Selection</dt><dd>{fmt(ov.selection_criteria)}</dd></div>
                    {k && (
                      <div>
                        <dt>Daily-loss limit</dt>
                        <dd>{k.dailyLossLimit != null ? `${signedUsd(k.dailyLossLimit)}${k.dailyLossRule ? ` · ${k.dailyLossRule}` : ""}` : `None${k.dailyLossRule ? `: ${k.dailyLossRule.replace(/^none:\s*/i, "")}` : ""}`}</dd>
                      </div>
                    )}
                  </dl>
                  {ov.rules?.length > 0 && (
                    <>
                      <h3>Rules</h3>
                      <ol className="sd-rule-list">
                        {ov.rules.map((rule, i) => (
                          <li key={i}>
                            <span className="sd-rule-n">{String(i + 1).padStart(2, "0")}</span>
                            <span>{rule}</span>
                          </li>
                        ))}
                      </ol>
                    </>
                  )}
                  {onOpenPositions && !detail.external_runner && (
                    <p className="small muted">Today's live legs and P&amp;L: <button className="strat-inline-link" onClick={onOpenPositions}>Positions →</button></p>
                  )}
                </section>
              </div>
              {!archived && <aside className="sd-side">
                {detail.external_runner ? (
                  <ExternalRunnerCard detail={detail} />
                ) : (
                  <SizingCard
                    detail={detail}
                    summary={summary}
                    fund={fundSizing(detail)}
                    onOpenAllocation={onOpenAllocation}
                    alloc={alloc}
                    setAlloc={setAlloc}
                    busy={busy}
                    onSet={() => act(() => api.allocate(keyName, Number(alloc)).then(() => setAlloc("")))}
                    keyName={keyName}
                    focusCap={focusCap}
                    onCapSaved={() => { setCapSaved((n) => n + 1); load(); }}
                    running={detail.running}
                  />
                )}
              </aside>}
            </div>

            <div className="sd-main sd-results" data-part="performance">
              <h2>Your results</h2>
              <p className="strat-caption">What this strategy really made, after fees.</p>
              <dl className="sd-perf-figs" aria-label="Performance">
                <div title="Realized this month (New York dates), net of fees"><dt>This month</dt><dd className={tone(month.value)}>{signedUsd(month.value)}</dd>
                  {month.note && <p className="unpriced-note">{month.note}</p>}</div>
                <div title="Realized this year (New York dates), net of fees"><dt>This year</dt><dd className={tone(year.value)}>{signedUsd(year.value)}</dd>
                  {year.note && <p className="unpriced-note">{year.note}</p>}</div>
                <div title={r ? `Winning ${r.unit} out of all recorded ${r.unit}` : "No recorded results yet"}>
                  <dt>Win rate</dt><dd>{r ? pct(r.winRate) : "—"}</dd>
                  {r && r.wins != null && <p>{`${r.wins} of ${r.count}`}</p>}
                </div>
                <div title="Largest fall from a running peak of recorded results">
                  <dt>Max drawdown</dt>
                  <dd className={tone(r?.drawdownUsd)}>
                    {r ? (r.drawdownUsd ? signedUsd(r.drawdownUsd) : usd(0)) : "—"}
                  </dd>
                </div>
              </dl>
              <StrategyPnl keyName={keyName} onRead={() => setPnlRead(true)} />
              {sessions?.length > 0 && (
                <section className="card sd-sessions" aria-label="Sessions">
                  <div className="sd-card-head">
                    <h2>Sessions</h2>
                    <span className="sd-card-meta">{sessions.length} recorded</span>
                  </div>
                  <div className="table-scroll">
                    <table className="table">
                      <thead>
                        <tr>
                          <th>Date</th>
                          <th>Outcome</th>
                          <th>Note</th>
                          <th className="num">Realized P&amp;L</th>
                          {anyFees(sessions) && <th className="num" title="Fees included in the realized figure; (est.) until Alpaca posts actual fees">Fees</th>}
                        </tr>
                      </thead>
                      <tbody>
                        {sessions.slice(0, 20).map((x, i) => (
                          <tr key={x.id ?? `${x.session_date}-${i}`}>
                            <td className="sd-date">{dayLabel(x.session_date)}</td>
                            <td><span className={"sd-dot " + (SESSION_TONE[x.status] || "")}><i aria-hidden="true" />{outcomeLabel(x)}</span></td>
                            <td className="sd-note">{x.reason || "—"}</td>
                            <td className={"num " + tone(x.realized_pnl ?? heldToExpiry(x)?.expectedPnl)}>
                              {x.realized_pnl == null && heldToExpiry(x)
                                ? <span title="Expected at expiry; books when the broker settles it">{signedUsd(heldToExpiry(x).expectedPnl)} <small className="muted">expected</small></span>
                                : x.pnl_status === "provisional"
                                  ? <span title="Max loss booked provisionally; replaced by the confirmed figure once the broker settles it">{signedUsd(x.realized_pnl)} <small className="strat-prov-note">provisional</small></span>
                                  : signedUsd(sessionFees(x)?.net ?? x.realized_pnl)}
                            </td>
                            {anyFees(sessions) && (() => {
                              const f = sessionFees(x);
                              return <td className="num" title={f?.gross != null ? `Gross ${signedUsd(f.gross)}` : undefined}>{f ? feesText(f.fees, f.status) : "—"}</td>;
                            })()}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </section>
              )}
            </div>

            <div data-part="backtests">
              <PartBoundary name="The backtest">
                {published ? <BacktestFull strategy={published} data={backtests.data} />
                  : hasPerformanceOverview(keyName) ? <section className="op-bt op-bt-full"><Badge /><h2>Backtest result</h2>
                    {backtests.data?.status === "published" ? <p className="op-sub">There is no backtest for this strategy.</p> : <Missing state={backtests} />}</section> : null}
                {(SHOW_OLDER_BACKTEST || !hasPerformanceOverview(keyName)) && (
                  <div className="op-bt op-bt-full"><Badge /><BacktestResults keyName={keyName} strategyName={ov.name} overview={hasPerformanceOverview(keyName)} /></div>
                )}
              </PartBoundary>
            </div>
        </>
      )}
    </div>
  );
}

// How the strategy sizes its positions. QQQ and XSP size from their share of the
// daily fund snapshot (set on the Allocation tab); any other strategy sizes from the
// allocation set here.
function SizingCard({ detail, summary, fund, onOpenAllocation, alloc, setAlloc, busy, onSet, keyName, onCapSaved, focusCap, running }) {
  const mode = useAccountMode();
  const [confirmLive, setConfirmLive] = useState(false);
  // The limit shared by both QQQ spreads comes with each one's own cap; saving either re-reads the other.
  const [pair, setPair] = useState(null);
  const [capSaves, setCapSaves] = useState({ own: 0, both: 0 });
  const onCapView = useCallback((v) => setPair(v?.pair ?? null), []);
  if (keyName === RANGE_EDGE_KEY && !fund) {
    return (
      <section className="card sd-controls sd-sizing" aria-label="Position sizing">
        <h2>Sizing</h2>
        <p className="strat-caption">No share of the account and no cap: it can&apos;t trade yet.</p>
      </section>
    );
  }
  const current = detail.capital_allocation || 0;
  const amount = Number(alloc);
  const valid = alloc !== "" && Number.isFinite(amount) && amount >= 0 && amount !== current;
  return (
    <section className="card sd-controls sd-sizing" aria-label="Position sizing">
      <h2>Sizing</h2>
      {fund ? (
        <>
          <div className="sd-size-pair">
            <div className="sd-size-figure">
              <span>Fund</span>
              <b>{fund.amount != null ? usd(fund.amount) : "\u2014"}</b>
              <p>{fund.percent != null ? `${fund.percent}% of account equity` : "Equity unavailable"}</p>
            </div>
            <div className="sd-size-figure">
              <span>Position</span>
              <b>{unitsText(fund.units, fund.unit)}</b>
              <p>{basisText(fund.basis) || "\u2014"}</p>
            </div>
          </div>
          <CapEditor key={`own-${capSaves.both}`} keyName={keyName} name={summary?.name || detail.name} focus={focusCap === true && !capSaves.both}
            onView={onCapView} onSaved={() => { setCapSaves((n) => ({ ...n, own: n.own + 1 })); onCapSaved?.(); }} />
          {pair && <CapEditor key={`both-${capSaves.own}`} keyName={BOTH_KEY} both focus={focusCap === "both" && !capSaves.own}
            onSaved={() => { setCapSaves((n) => ({ ...n, both: n.both + 1 })); onCapSaved?.(); }} />}
          {keyName === RANGE_EDGE_KEY && running && pairView(pair)?.full && <p className="re-warn small">{NO_ROOM}</p>}
          {keyName === RANGE_EDGE_KEY && pairView(pair)?.tight && <p className="strat-caption">{LIMIT_WARNING}</p>}
          {onOpenAllocation && (
            <button type="button" className="btn" onClick={onOpenAllocation}>
              Set percentages on the Allocation tab
            </button>
          )}
        </>
      ) : (
        <>
          <div className="sd-size-figure">
            <span>Allocation</span>
            <b>{usd(current)}</b>
          </div>
          <form
            className="sd-size-form"
            onSubmit={(e) => {
              e.preventDefault();
              if (!valid || busy) return;
              if (needsRealMoneyCare(mode) && !confirmLive) setConfirmLive(true);
              else {
                setConfirmLive(false);
                onSet();
              }
            }}
          >
            <label htmlFor="sd-alloc-input">New allocation</label>
            <div className="sd-size-input">
              <span aria-hidden="true">$</span>
              <input
                id="sd-alloc-input"
                type="number"
                inputMode="decimal"
                min="0"
                step="100"
                placeholder={String(current)}
                value={alloc}
                onChange={(e) => setAlloc(e.target.value)}
              />
              <button type="submit" className={"btn" + (confirmLive ? " danger" : valid ? " primary" : "")} disabled={busy || !valid}>
                {busy ? "Saving…" : confirmLive ? "Confirm (real money)" : "Update"}
              </button>
            </div>
            {confirmLive && <span className="real-money">{realMoneyWarning(mode, "change this strategy's trading allocation")}</span>}
          </form>
        </>
      )}
      <dl className="sd-kv">
        {!fund && <div><dt>Contracts cap</dt><dd>{fmt(detail.contracts)}</dd></div>}
        <div>
          <dt>Broker</dt>
          <dd>
            <span className={"sd-dot " + (detail.broker_connected ? "live" : "bad")}>
              <i aria-hidden="true" />{detail.broker_connected ? "Connected" : "Disconnected"}
            </span>
          </dd>
        </div>
      </dl>
      {fund && <p className="strat-caption">This strategy sizes from the daily fund snapshot, so there is no per-strategy dollar allocation to set.</p>}
      {summary && !isOptions(summary) && (
        <p className="strat-caption">
          Each trade is sized into whole shares from this allocation and the per-trade risk %, capped by allocation ÷ entry price. Orders go to
          the {brokerLabel(mode)} account.
        </p>
      )}
    </section>
  );
}

// A strategy that executes outside this app (e.g. the QQQ credit spread under its
// own LaunchAgent). Read-only: shows the in-app switch as Off with the server's
// reason, plus today's state read from the external runner. No activate/allocate.
function ExternalRunnerCard({ detail }) {
  const ext = detail.external || {};
  const today = ext.today;
  const pos = today?.position;
  return (
    <section className="card sd-controls" aria-label="External runner">
      <h2>External runner</h2>
      <label className="sd-switch" title={detail.activation_blocked || ""}>
        <input type="checkbox" role="switch" checked={false} disabled aria-label="Run in this app" />
        <span>Run in this app: <b>Off</b></span>
      </label>
      {detail.activation_blocked && <p className="strat-caption">{detail.activation_blocked}</p>}
      {!ext.found ? (
        <p className="strat-caption">Runner folder not found on this host ({fmt(ext.live_dir)})</p>
      ) : (
        <dl className="sd-kv">
          <div>
            <dt>Service</dt>
            <dd>
              <span className={"sd-dot " + (ext.daemon_running ? "live" : "")}><i aria-hidden="true" />{ext.daemon_running ? "Running" : "Not running"}</span>
              {ext.pid ? <span className="muted small"> · pid {ext.pid}</span> : null}
            </dd>
          </div>
          <div><dt>Runner</dt><dd><code>{fmt(ext.runner)}</code></dd></div>
          <div><dt>Session</dt><dd>{fmt(today?.session_date)}</dd></div>
          <div><dt>Entry</dt><dd>{fmt(today?.entry)}</dd></div>
          <div><dt>15:30 check</dt><dd>{fmt(today?.checkpoint)}</dd></div>
          <div><dt>Final close</dt><dd>{fmt(today?.final_close)}</dd></div>
          <div>
            <dt>Today's spread</dt>
            <dd>
              {pos
                ? `${pos.ticker} ${pos.spread} ${fmt(pos.short_strike)}/${fmt(pos.long_strike)} ×${fmt(pos.quantity)} @ ${fmt(pos.credit_per_share)} credit (${fmt(pos.status)})`
                : "—"}
            </dd>
          </div>
        </dl>
      )}
    </section>
  );
}
