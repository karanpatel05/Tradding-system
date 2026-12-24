import { useEffect, useMemo, useState } from "react";
import { api } from "../api.js";
import { useStrategies, useStrategyRecords, useStrategyRisk } from "../hooks/useStrategies.js";
import StrategyDetail from "./StrategyDetail.jsx";
import { LiveUpdated, StrategyLegs, pnlAwaitingExpiry, useLiveStrategyPositions } from "./LiveStrategyPositions.jsx";
import {
  usd,
  signedUsd,
  signedPercent,
  tone,
  hasPerformanceOverview,
  strategyStatus,
  canToggle,
  ToggleButton,
} from "./strategyUi.jsx";
import { allocatedCapital, fundTotals, listedStrategies, pnlPercent, provisionalPart, recordFigures, sumKnown } from "./strategyData.js";
import { StrategyPanel, todayOf } from "./StrategyCard.jsx";
import { useAccountMode } from "../hooks/useAccountMode.js";
import { brokerLabel } from "./accountMode.js";
import "./strategies.css";

const sessionDateLabel = (iso) => {
  const d = iso ? new Date(iso + "T12:00:00Z") : new Date();
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: iso ? "UTC" : "America/New_York" });
};

// Combined wins over recorded sessions or paper trades (backtests are not mixed in).
function combinedRecord(records) {
  const rows = records.map(recordFigures).filter((r) => r && r.source !== "backtest" && r.wins != null);
  if (!rows.length) return null;
  const wins = rows.reduce((a, r) => a + r.wins, 0);
  const count = rows.reduce((a, r) => a + r.count, 0);
  return { wins, count, rate: count ? wins / count : null };
}

export default function StrategiesTab({ focus, onFocusHandled, onOpenAllocation }) {
  // Shared with Overview: cached data shows at once, a refresh runs behind it.
  const directory = useStrategies();
  const strategies = useMemo(() => listedStrategies(directory.data?.strategies || []), [directory.data]);
  const sessionDate = directory.data?.session_date || null;
  const loading = directory.updating || (!directory.data && !directory.error);
  const error = directory.error;
  const [detail, setDetail] = useState(focus);
  const [confirming, setConfirming] = useState(null);
  const [busy, setBusy] = useState(false);
  const [actionMsg, setActionMsg] = useState(null);
  const [reloads, setReloads] = useState(0);
  // Above the detail view's early return: hooks must run on every render (React #300).
  const mode = useAccountMode();
  const ready = strategies.filter((s) => s.ready && !s.archived);
  const tracked = ready.filter((s) => !s.external_runner);
  const showLive = detail ? tracked.some((s) => s.key === detail.key) : tracked.length > 0;
  const live = useLiveStrategyPositions(showLive, reloads);
  const records = useStrategyRecords(ready.map((s) => s.key), reloads);
  const risks = useStrategyRisk(ready.map((s) => s.key), reloads);
  const holdings = detail ? live.snapshot?.strategies?.[detail.key] : undefined;
  const positionSymbols = holdings?.positions?.map((leg) => leg.symbol).join(",");

  // Explicit reloads (Refresh, after start/pause) bypass the cache and refresh the panels too.
  const load = () => {
    setReloads((n) => n + 1);
    return directory.refresh({ force: true }).catch(() => {});
  };
  useEffect(() => {
    if (focus) {
      setDetail(focus);
      onFocusHandled?.();
    }
  }, [focus, onFocusHandled]);

  function openStrategy(key, view, focusCap = false) {
    setDetail({ key, view, focusCap });
  }

  if (detail)
    return (
      <StrategyDetail
        key={detail.key}
        keyName={detail.key}
        positionSymbols={positionSymbols}
        awaitingSettlement={holdings && pnlAwaitingExpiry(holdings)}
        initialView={detail.view}
        focusCap={Boolean(detail.focusCap)}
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
  const funds = fundTotals(strategies);
  const fundBase = funds?.amount ?? allocatedCapital(strategies);
  const liveRowOf = (s) => (live.error || s.external_runner ? undefined : live.snapshot?.strategies?.[s.key]);
  const todays = ready.map((s) => todayOf(s, liveRowOf(s), Boolean(live.error)));
  const todayTotal = sumKnown(todays.map((t) => t.value));
  const anyLive = todays.some((t) => t.live);
  // The part of today's total that is a provisionally booked max loss (QQQ held to expiry).
  const todayProvisional = provisionalPart(todays);
  const monthTotal = sumKnown(ready.map((s) => s.month_pnl));
  // Strategies without a figure are left out of a total; say so rather than hide it.
  const partial = (values, total) => {
    const missing = total == null ? 0 : values.filter((v) => !Number.isFinite(v)).length;
    return missing ? `partial: ${missing} without data` : null;
  };
  const todayPartial = partial(todays.map((t) => t.value), todayTotal);
  const monthPartial = partial(ready.map((s) => s.month_pnl), monthTotal);
  const combined = combinedRecord(ready.map((s) => records[s.key]));
  const executions = [...new Set(ready.map((s) => s.execution).filter(Boolean))];
  // Cached figures stay up while a refresh runs; dashes only before data or after a failed load.
  const dash = !directory.data || error;
  const pctOf = (v) => {
    const p = pnlPercent(v, fundBase);
    return p == null ? null : `${signedPercent(p)} of funds`;
  };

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

  return (
    <div className="strategies-tab">
      <header className="strat-head">
        <div>
          <span className="strat-eyebrow"><i aria-hidden="true" />{sessionDateLabel(live.snapshot?.session_date || sessionDate)} · New York session</span>
          <h1>Strategies</h1>
          <p className="strat-lede">
            {dash ? "Rules, funds and today's result for each strategy" : [
              `${running.length} of ${ready.length} running`,
              executions.length ? executions.join(" · ") : brokerLabel(mode),
              funds?.basis === "today" ? "funds from today's 09:30 snapshot" : funds?.basis === "projected" ? "funds projected at live equity" : null,
            ].filter(Boolean).join(" · ")}
          </p>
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
          <dt>Today</dt>
          <dd className={dash ? "" : tone(todayTotal)}>{dash ? "—" : signedUsd(todayTotal)}</dd>
          <p>{dash ? "" : [pctOf(todayTotal), anyLive ? "realized + open" : "realized", todayPartial].filter(Boolean).join(" · ")}</p>
          {!dash && todayProvisional != null && <p className="strat-prov-note">Includes {signedUsd(todayProvisional)} provisional (held to expiry)</p>}
        </div>
        <div title="Realized this month for the strategies listed here. The journal also counts the retired SPY strategy's past days and keeps a few small, accepted fee differences, so its totals can differ slightly.">
          <dt>Month to date</dt>
          <dd className={dash ? "" : tone(monthTotal)}>{dash ? "—" : signedUsd(monthTotal)}</dd>
          <p>{dash ? "" : [pctOf(monthTotal) || "Realized this month", monthPartial].filter(Boolean).join(" · ")}</p>
          {!dash && todayProvisional != null && <p className="strat-prov-note">Includes today's provisional figure</p>}
        </div>
        <div>
          <dt>{funds ? "Funds" : "Allocated capital"}</dt>
          <dd>{dash ? "—" : usd(fundBase)}</dd>
          <p>
            {funds ? funds.parts.map((p) => `${p.label} ${p.percent ?? "—"}%`).join(" · ") : "Across running strategies"}
            {funds && onOpenAllocation && <> · <button className="strat-inline-link" onClick={onOpenAllocation}>Edit split</button></>}
          </p>
        </div>
        <div title="Winning sessions across recorded sessions; backtests are not included">
          <dt>Track record</dt>
          <dd>{combined ? <>{combined.wins}<small>/ {combined.count}</small></> : "—"}</dd>
          <p>{combined ? `winning sessions · ${Math.round(combined.rate * 100)}%` : "No recorded sessions yet"}</p>
        </div>
      </dl>

      <section className="strat-panels" aria-label="Strategies">
        {loading && !strategies.length ? (
          <div className="card empty" role="status">Loading strategies…</div>
        ) : !ready.length ? (
          <div className="card empty">{error ? "Strategy data is unavailable. Try Refresh." : "No strategies are ready yet."}</div>
        ) : (
          ready.map((s, i) => {
            const st = strategyStatus(s);
            const performanceOverview = hasPerformanceOverview(s.key);
            const liveRow = liveRowOf(s);
            return (
              <StrategyPanel
                key={s.key}
                s={s}
                today={todays[i]}
                record={records[s.key]}
                risk={risks[s.key]}
                onEditCap={() => openStrategy(s.key, "overview", true)}
                actions={
                  <>
                    {canToggle(s) ? (
                      <ToggleButton
                        s={s}
                        primary
                        busy={busy}
                        confirming={confirming === s.key}
                        onAsk={() => setConfirming(s.key)}
                        onConfirm={() => toggle(s)}
                        onCancel={() => setConfirming(null)}
                      />
                    ) : (
                      <span className="muted small" title={st.title}>{s.external_runner ? "Runs externally" : st.title || "Unavailable"}</span>
                    )}
                    {(performanceOverview || s.has_backtest_reports) && (
                      <button
                        className="btn"
                        aria-label={`View ${performanceOverview ? "overview" : "backtest results"} for ${s.name}`}
                        onClick={() => openStrategy(s.key, performanceOverview ? "overview" : "backtests")}
                      >
                        {performanceOverview ? "Details" : "Backtest results"}
                      </button>
                    )}
                  </>
                }
                legs={
                  s.external_runner ? (
                    <p className="strat-live-empty">Legs are tracked by the external runner.</p>
                  ) : (
                    <>
                      <div className="strat-panel-legs-head">
                        <h4>Legs today</h4>
                        <LiveUpdated live={live} />
                      </div>
                      <StrategyLegs strategy={s} data={liveRow} loading={!live.snapshot && !live.error} />
                    </>
                  )
                }
              />
            );
          })
        )}
      </section>

      {(archive.length > 0 || placeholders.length > 0) && (
        <div className="strat-note strat-archive">
          {archive.map((s) => (
            <span key={s.key} className="strat-archive-item">
              <span>
                Archived: {s.name}
                {/* An archived strategy still finishing its last session. */}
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
            </span>
          ))}
          {placeholders.length > 0 && (
            <span className="strat-soon" title={placeholders.map((s) => s.name).join(", ")}>
              {placeholders.length} more {placeholders.length === 1 ? "strategy" : "strategies"} in development
            </span>
          )}
        </div>
      )}
    </div>
  );
}
