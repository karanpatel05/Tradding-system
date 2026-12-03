import { useEffect, useState } from "react";
import { api } from "../api.js";
import StrategyDetail from "./StrategyDetail.jsx";
import LiveStrategyPositions, { liveSessionPnl, pnlAwaitingExpiry, useLiveStrategyPositions } from "./LiveStrategyPositions.jsx";
import {
  usd,
  signedUsd,
  pct,
  tone,
  humanize,
  hasPerformanceOverview,
  strategyStatus,
  canToggle,
  StatusMark,
  ToggleButton,
  SessionRail,
  scheduleOf,
} from "./strategyUi.jsx";
import { allocatedCapital, allocationBudget, fundLine, withReplacements } from "./strategyData.js";
import "./strategies.css";

const sessionDateLabel = (iso) => {
  const d = iso ? new Date(iso + "T12:00:00Z") : new Date();
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: iso ? "UTC" : "America/New_York" });
};
const universeOf = (s) => (s.universe?.length ? s.universe.join(", ") : s.selected_symbol || "—");

function ResearchSnapshot({ strategy, record, error }) {
  let body;
  if (error) body = <p className="muted small">Research results unavailable: {error}</p>;
  else if (!record) body = <p className="muted small" role="status">Loading…</p>;
  else if (record.source === "backtest")
    body = (
      <>
        <dl className="strat-metrics">
          <div><dt>Trades</dt><dd>{record.trades ?? "—"}</dd></div>
          <div><dt>Win rate</dt><dd>{pct(record.win_rate)}</dd></div>
          <div><dt>Max drawdown</dt><dd className="neg">{pct(record.max_drawdown_pct, 1)}</dd></div>
        </dl>
        <p className="strat-caption">
          Backtest on {record.symbol || "its universe"}, {record.timeframe} window, {record.first_date} to {record.last_date}
        </p>
      </>
    );
  else if (record.source === "paper" || record.source === "sessions") {
    const other =
      record.source === "sessions"
        ? [record.skipped && `${record.skipped} skipped, missed or failed without P&L`, record.killed && `${record.killed} killed or errored`, record.open && `${record.open} in progress`].filter(Boolean).join(" · ")
        : "";
    body = (
      <>
        <dl className="strat-metrics">
          <div><dt>Sessions</dt><dd>{record.sessions}</dd></div>
          <div><dt>Win rate</dt><dd>{pct(record.win_rate)}</dd></div>
          <div><dt>Max drawdown</dt><dd className={record.max_drawdown < 0 ? "neg" : ""}>{signedUsd(record.max_drawdown)}</dd></div>
        </dl>
        <p className="strat-caption">
          {record.sessions ? `Net ${signedUsd(record.net_pnl)}, ${record.first_date} to ${record.last_date}` : "No settled sessions yet"}
          {other ? ` · ${other}` : ""}
        </p>
        <p className="strat-caption">
          {record.source === "sessions"
            ? "Realized P&L per session, including unwind losses. Not a backtest."
            : "From the app's trade ledger. Not a backtest."}
        </p>
      </>
    );
  } else if (record.source === "external") body = <p className="muted">{record.note}</p>;
  else body = <p className="muted">No results yet. Simulated sessions appear here after the first closed trade.</p>;
  return (
    <section className="card strat-research" aria-label={`Research results for ${strategy.name}`}>
      <h2>Track record</h2>
      {body}
    </section>
  );
}

export default function StrategiesTab({ focus, onFocusHandled, onOpenAllocation }) {
  const [strategies, setStrategies] = useState([]);
  const [sessionDate, setSessionDate] = useState(null);
  const [detail, setDetail] = useState(focus);
  const [selectedKey, setSelectedKey] = useState(focus?.key ?? null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [confirming, setConfirming] = useState(null);
  const [busy, setBusy] = useState(false);
  const [actionMsg, setActionMsg] = useState(null);
  const [record, setRecord] = useState(null);
  const [recordError, setRecordError] = useState(null);
  const [selDetail, setSelDetail] = useState(null);
  const [reloads, setReloads] = useState(0);
  const ready = strategies.filter((s) => s.ready && !s.archived);
  const tracked = ready.filter((s) => !s.external_runner);
  const showLive = detail ? tracked.some((s) => s.key === detail.key) : tracked.length > 0;
  const live = useLiveStrategyPositions(showLive, reloads);
  const holdings = live.snapshot?.strategies?.[detail?.key || selectedKey];
  const positionSymbols = holdings?.positions?.map((leg) => leg.symbol).join(",");

  const load = () => {
    setLoading(true);
    return api
      .strategies()
      .then((d) => {
        const list = withReplacements(d.strategies || []);
        setStrategies(list);
        setSessionDate(d.session_date || null);
        setError(null);
        setReloads((n) => n + 1);
        setSelectedKey((k) => (k && list.some((s) => s.key === k && s.ready && !s.archived) ? k : list.find((s) => s.ready && !s.archived)?.key || null));
      })
      .catch((e) => setError(e.message))
      .finally(() => setLoading(false));
  };
  useEffect(() => {
    load();
  }, []);
  useEffect(() => {
    if (focus) {
      setDetail(focus);
      onFocusHandled?.();
    }
  }, [focus, onFocusHandled]);
  useEffect(() => {
    if (!selectedKey) return;
    let alive = true;
    setRecord(null);
    setRecordError(null);
    api
      .strategyRecord(selectedKey)
      .then((r) => alive && setRecord(r))
      .catch((e) => alive && setRecordError(e.status === 404 ? "this server does not provide it yet" : e.message));
    return () => {
      alive = false;
    };
  }, [selectedKey, reloads]);
  useEffect(() => {
    if (!selectedKey || detail) return;
    let alive = true;
    api
      .strategy(selectedKey)
      .then((d) => alive && setSelDetail(d))
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [selectedKey, detail, reloads, positionSymbols]);

  function openStrategy(key, view) {
    setSelectedKey(key);
    setDetail({ key, view });
  }

  if (detail)
    return (
      <StrategyDetail
        key={detail.key}
        keyName={detail.key}
        positionSymbols={positionSymbols}
        awaitingSettlement={holdings && pnlAwaitingExpiry(holdings)}
        initialView={detail.view}
        summary={strategies.find((s) => s.key === detail.key) || null}
        onOpenAllocation={onOpenAllocation}
        onBack={() => {
          setDetail(null);
          load();
        }}
      />
    );

  const archive = strategies.filter((s) => s.archived);
  const placeholders = strategies.filter((s) => !s.ready);
  const running = ready.filter((s) => s.running);
  const allocated = allocatedCapital(strategies);
  const liveRows = tracked.map((s) => live.snapshot?.strategies?.[s.key]);
  const pendingExpiry = liveRows.some(pnlAwaitingExpiry);
  const pnls = liveRows.map(liveSessionPnl);
  const sessionPnl = !live.error && pnls.length && pnls.every(Number.isFinite)
    ? pnls.reduce((a, b) => a + b, 0) : null;
  const executions = [...new Set(ready.map((s) => s.execution).filter(Boolean))];
  const selected = ready.find((s) => s.key === selectedKey) || null;
  const selLive = selected && selDetail?.overview?.key === selected.key ? selDetail : null;
  const selSchedule = selLive ? scheduleOf(selLive.overview, selLive.session?.scheduled) : {};

  const toggle = async (s) => {
    setBusy(true);
    setActionMsg(null);
    try {
      await (s.running ? api.stop(s.key) : api.activate(s.key));
      setActionMsg({ ok: true, text: `${s.name} ${s.running ? "paused" : "started"}` });
      await load();
    } catch (e) {
      setActionMsg({
        ok: false,
        text: `Could not ${s.running ? "pause" : "start"} ${s.name}: ${e.message}`,
      });
    } finally {
      setBusy(false);
      setConfirming(null);
    }
  };
  const toggleProps = (s, primary) => ({
    s,
    primary,
    busy,
    confirming: confirming === s.key + (primary ? ":card" : ":row"),
    onAsk: () => setConfirming(s.key + (primary ? ":card" : ":row")),
    onConfirm: () => toggle(s),
    onCancel: () => setConfirming(null),
  });
  const dash = loading || error;

  return (
    <div className="strategies-tab">
      <header className="strat-head">
        <div>
          <h1>Strategies</h1>
          <p className="strat-lede">Rules, allocation and today's result for each strategy</p>
        </div>
        <div className="strat-session">
          <span className="strat-date">{sessionDateLabel(live.snapshot?.session_date || sessionDate)} · New York session</span>
          <button className="btn ghost tiny" onClick={load} disabled={loading} aria-label="Refresh strategies">
            {loading ? "Refreshing…" : "Refresh"}
          </button>
        </div>
      </header>
      {error && (
        <div className="banner error" role="alert">
          Could not load strategies: {error}
        </div>
      )}
      {actionMsg && (
        <div className={"banner " + (actionMsg.ok ? "ok" : "error")} role="status">
          {actionMsg.text}
        </div>
      )}

      <dl className="strat-figures">
        <div>
          <dt>Running</dt>
          <dd>{dash ? "—" : running.length}{!dash && <small>of {ready.length}</small>}</dd>
        </div>
        <div>
          <dt>Allocated capital</dt>
          <dd>{dash ? "—" : usd(allocated)}</dd>
          <p>Across running strategies</p>
        </div>
        <div>
          <dt>{pendingExpiry ? "Session P&L so far" : "Live session P&L"}</dt>
          <dd className={tone(sessionPnl)}>{signedUsd(sessionPnl)}</dd>
          <p>{pendingExpiry ? "Excludes options awaiting settlement" : "Realized today + open P&L"}</p>
        </div>
        <div>
          <dt>Execution</dt>
          <dd>Paper</dd>
          <p>{executions.length ? executions.join(" · ") : "See Connections for routing"}</p>
        </div>
      </dl>

      {tracked.length > 0 && <LiveStrategyPositions strategies={tracked} live={live} />}

      <section className="card strat-list" aria-label="Strategies">
        {loading && !strategies.length ? (
          <div className="empty" role="status">Loading strategies…</div>
        ) : !ready.length ? (
          <div className="empty">{error ? "Strategy data is unavailable. Try Refresh." : "No strategies are ready yet."}</div>
        ) : (
          <div className="table-scroll">
            <table className="table strat-table">
              <thead>
                <tr>
                  <th>Strategy</th>
                  <th className="col-universe">Universe</th>
                  <th className="num">Allocation</th>
                  <th className="num">Realized today</th>
                  <th className="num col-month">Month</th>
                  <th className="num">Year</th>
                  <th>Status</th>
                  <th aria-label="Action" />
                </tr>
              </thead>
              <tbody>
                {ready.map((s) => {
                  const st = strategyStatus(s);
                  const performanceOverview = hasPerformanceOverview(s.key);
                  const liveRow = live.snapshot?.strategies?.[s.key];
                  const realizedToday = liveRow ? liveRow.realized_pnl : s.session_pnl;
                  return (
                    <tr key={s.key} className={s.key === selectedKey ? "selected" : ""} onClick={() => setSelectedKey(s.key)}>
                      <td className="strat-name-cell">
                        <button
                          className="strat-name"
                          aria-pressed={s.key === selectedKey}
                          onClick={(e) => {
                            e.stopPropagation();
                            setSelectedKey(s.key);
                          }}
                        >
                          {s.name}
                        </button>
                        {s.category && <div className="strat-sub">{s.category}</div>}
                        {(performanceOverview || s.has_backtest_reports) && (
                          <button
                            className="strat-report-link"
                            aria-label={`View ${performanceOverview ? "overview" : "backtest results"} for ${s.name}`}
                            onClick={(e) => {
                              e.stopPropagation();
                              openStrategy(s.key, performanceOverview ? "overview" : "backtests");
                            }}
                          >
                            {performanceOverview ? "Overview" : "Backtest results"} <span aria-hidden="true">→</span>
                          </button>
                        )}
                      </td>
                      <td className="strat-mono col-universe">{universeOf(s)}</td>
                      <td className="num">{fundLine(s.sizing, usd) || usd(allocationBudget(s))}</td>
                      <td
                        className={"num " + tone(realizedToday)}
                        title={realizedToday == null ? (s.external_runner ? "Tracked by the external runner, not this app" : "Realized P&L unavailable") : undefined}
                      >
                        {signedUsd(realizedToday)}
                      </td>
                      <td className={"num col-month " + tone(s.month_pnl)}>{signedUsd(s.month_pnl)}</td>
                      <td className={"num " + tone(s.year_pnl)}>{signedUsd(s.year_pnl)}</td>
                      <td><StatusMark s={s} /></td>
                      <td className="strat-action" onClick={(e) => e.stopPropagation()}>
                        {canToggle(s) ? (
                          <ToggleButton {...toggleProps(s, false)} />
                        ) : (
                          <span className="muted small" title={st.title}>{s.external_runner ? "Runs externally" : "Unavailable"}</span>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
        {archive.map((s) => (
          <div className="strat-note strat-archive" key={s.key}>
            <span>
              {s.name}
              {s.replaced_by ? ` · ${s.activation_blocked}` : ""}
              {/* An archived strategy still finishing its last session (e.g. SPY after XSP replaced it). */}
              {s.status === "exiting"
                ? ` · ${s.controls?.blocked_reason || "Finishing its existing session"}`
                : s.running ? " · Managing existing positions" : ""}
            </span>
            <button className="strat-report-link" onClick={() => openStrategy(s.key, "overview")}>Session history</button>
            {s.has_backtest_reports && !hasPerformanceOverview(s.key) && (
              <button className="strat-report-link" onClick={() => openStrategy(s.key, "backtests")}>
                Archived backtests
              </button>
            )}
          </div>
        ))}
        {placeholders.length > 0 && (
          <p className="strat-note">
            {placeholders.length} more in development: {placeholders.map((s) => s.name).join(", ")}
          </p>
        )}
      </section>

      {selected && (
        <div className="strat-bottom">
          <section className="card strat-selected" aria-label={`${selected.name} summary`}>
            <div className="strat-selected-head">
              <div>
                <h2>{selected.name}</h2>
                {selected.category && <div className="strat-sub">{selected.category}</div>}
              </div>
              <StatusMark s={selected} />
            </div>
            {selected.description && <p className="strat-desc">{selected.description}</p>}
            <SessionRail entry={selSchedule.entry} exit={selSchedule.exit} compact />
            <dl className="strat-facts">
              <div><dt>Universe</dt><dd className="strat-mono">{universeOf(selected)}</dd></div>
              <div><dt>Allocation</dt><dd>{fundLine(selected.sizing, usd) || usd(allocationBudget(selected))}</dd></div>
              <div><dt>Execution</dt><dd>{selected.execution || "—"}</dd></div>
              <div><dt>Phase</dt><dd>{selLive ? humanize(selLive.phase || selLive.status) : "—"}</dd></div>
            </dl>
            {!canToggle(selected) && strategyStatus(selected).title && <p className="muted small">{strategyStatus(selected).title}</p>}
            <div className="strat-actions">
              <ToggleButton {...toggleProps(selected, true)} />
              <button className="btn" onClick={() => openStrategy(selected.key, "overview")}>Open details</button>
            </div>
          </section>
          <ResearchSnapshot strategy={selected} record={record} error={recordError} />
        </div>
      )}
    </div>
  );
}
