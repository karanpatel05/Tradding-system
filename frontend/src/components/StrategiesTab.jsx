import { useEffect, useMemo, useState } from "react";
import { api } from "../api.js";
import { useLegsVersion, useStrategies } from "../hooks/useStrategies.js";
import StrategyDetail from "./StrategyDetail.jsx";
import LiveStrategyPositions, { liveSessionPnl, pnlApproximate, pnlAwaitingExpiry, useLiveStrategyPositions } from "./LiveStrategyPositions.jsx";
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
import { allocatedCapital, allocationBudget, fundTotals, withReplacements } from "./strategyData.js";
import StrategyCard, { ComingSoonCard, cardSizing, todayOf } from "./StrategyCard.jsx";
import "./strategies.css";

const sessionDateLabel = (iso) => {
  const d = iso ? new Date(iso + "T12:00:00Z") : new Date();
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: iso ? "UTC" : "America/New_York" });
};
const firstReady = (list) => list.find((s) => s.ready && !s.archived)?.key || null;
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
  // Shared with Overview: cached data shows at once, a refresh runs behind it.
  const directory = useStrategies();
  const strategies = useMemo(() => withReplacements(directory.data?.strategies || []), [directory.data]);
  const sessionDate = directory.data?.session_date || null;
  const loading = directory.updating || (!directory.data && !directory.error);
  const error = directory.error;
  const [detail, setDetail] = useState(focus);
  const [selectedKey, setSelectedKey] = useState(focus?.key ?? firstReady(strategies));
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
  // Refetch the selected strategy when its legs change, not when the live snapshot first arrives.
  const legs = useLegsVersion(positionSymbols);

  // Explicit reloads (Refresh, after start/pause) bypass the cache and refresh the panels too.
  const load = () => {
    setReloads((n) => n + 1);
    return directory.refresh({ force: true }).catch(() => {});
  };
  useEffect(() => {
    if (!strategies.length) return;
    setSelectedKey((k) => (k && strategies.some((s) => s.key === k && s.ready && !s.archived) ? k : firstReady(strategies)));
  }, [strategies]);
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
  }, [selectedKey, detail, reloads, legs]);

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
          // Reuses the cached summary when it is fresh; refreshes behind it otherwise.
          directory.refresh().catch(() => {});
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
  const approxPnl = liveRows.some(pnlApproximate);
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
  // Cached figures stay up while a refresh runs; dashes only before data or after a failed load.
  const dash = !directory.data || error;

  const funds = fundTotals(strategies);
  const sizingOf = cardSizing;

  return (
    <div className="strategies-tab">
      <header className="strat-head">
        <div>
          <span className="strat-eyebrow"><i aria-hidden="true" />{sessionDateLabel(live.snapshot?.session_date || sessionDate)} · New York session</span>
          <h1>Strategies</h1>
          <p className="strat-lede">Rules, funds and today's result for each strategy</p>
        </div>
        <div className="strat-session">
          <button className="btn strat-refresh" onClick={load} disabled={loading} aria-label="Refresh strategies">
            {loading ? (directory.data ? "Updating…" : "Refreshing…") : "Refresh"}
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
          <p>{dash ? "" : running.length === ready.length ? "All strategies on" : `${ready.length - running.length} paused or blocked`}</p>
        </div>
        {funds ? (
          <div>
            <dt>Allocated funds</dt>
            <dd>{dash ? "—" : usd(funds.amount)}</dd>
            <p>
              {funds.parts.map((p) => `${p.label} ${p.percent ?? "—"}%`).join(" · ")}
              {funds.basis ? ` · ${funds.basis === "today" ? "today's snapshot" : "projected"}` : ""}
              {onOpenAllocation && <> · <button className="strat-inline-link" onClick={onOpenAllocation}>Edit split</button></>}
            </p>
          </div>
        ) : (
          <div>
            <dt>Allocated capital</dt>
            <dd>{dash ? "—" : usd(allocated)}</dd>
            <p>Across running strategies</p>
          </div>
        )}
        <div>
          <dt>{pendingExpiry ? "Session P&L so far" : "Live session P&L"}</dt>
          <dd className={tone(sessionPnl)}>
            {signedUsd(sessionPnl)}{approxPnl && Number.isFinite(sessionPnl) && <small className="strat-approx"> approx.</small>}
          </dd>
          <p>{pendingExpiry ? "Excludes options awaiting settlement" : "Realized today + open P&L"}
            {approxPnl && Number.isFinite(sessionPnl) && " · a long leg without a quote is valued at its last mark or $0"}</p>
        </div>
        <div>
          <dt>Execution</dt>
          <dd>Paper</dd>
          <p>{executions.length ? executions.join(" · ") : "See Connections for routing"}</p>
        </div>
      </dl>

      <section className="strat-cards" aria-label="Strategies">
        {loading && !strategies.length ? (
          <div className="card empty" role="status">Loading strategies…</div>
        ) : !ready.length ? (
          <div className="card empty">{error ? "Strategy data is unavailable. Try Refresh." : "No strategies are ready yet."}</div>
        ) : (
          ready.map((s) => {
            const st = strategyStatus(s);
            const performanceOverview = hasPerformanceOverview(s.key);
            return (
              <StrategyCard
                key={s.key}
                s={s}
                today={todayOf(s, live.error ? undefined : live.snapshot?.strategies?.[s.key], Boolean(live.error))}
                selected={s.key === selectedKey}
                onSelect={setSelectedKey}
              >
                {canToggle(s) ? (
                  <ToggleButton {...toggleProps(s, false)} />
                ) : (
                  <span className="muted small" title={st.title}>{s.external_runner ? "Runs externally" : "Unavailable"}</span>
                )}
                {(performanceOverview || s.has_backtest_reports) && (
                  <button
                    className="strat-report-link"
                    aria-label={`View ${performanceOverview ? "overview" : "backtest results"} for ${s.name}`}
                    onClick={() => openStrategy(s.key, performanceOverview ? "overview" : "backtests")}
                  >
                    {performanceOverview ? "Overview" : "Backtest results"} <span aria-hidden="true">→</span>
                  </button>
                )}
              </StrategyCard>
            );
          })
        )}
        <ComingSoonCard strategies={placeholders} />
      </section>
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

      {tracked.length > 0 && <LiveStrategyPositions strategies={tracked} live={live} />}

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
              {sizingOf(selected) ? (
                <div><dt>Fund</dt><dd>{sizingOf(selected).fund}<small>{sizingOf(selected).position}</small></dd></div>
              ) : (
                <div><dt>Allocation</dt><dd>{usd(allocationBudget(selected))}</dd></div>
              )}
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
