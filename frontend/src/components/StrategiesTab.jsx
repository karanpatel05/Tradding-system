// Strategies: how each strategy trades, whether it's on, how big it trades and how it has
// done (one home per figure). Today's positions and P&L live on Positions; the account's
// figures on Overview.
import { useEffect, useMemo, useState } from "react";
import { api } from "../api.js";
import { useStrategies, useStrategyRecords } from "../hooks/useStrategies.js";
import StrategyDetail from "./StrategyDetail.jsx";
import StrategyListCard from "./StrategyListCard.jsx";
import RangeEdgeCard, { showRangeEdgeCard } from "./RangeEdgeCard.jsx";
import { listedStrategies } from "./strategyData.js";
import { isOn, pausedText } from "./strategySwitch.js";
import { countedStrategies, executionsOf } from "./rangeEdge.js";
import { useAccountMode } from "../hooks/useAccountMode.js";
import { brokerLabel } from "./accountMode.js";
import "./strategies.css";
import "./strategies-redesign.css";


export default function StrategiesTab({ focus, onFocusHandled, onOpenAllocation, onOpenPositions, onOpenBacktests }) {
  // Shared with Overview: cached data shows at once, a refresh runs behind it.
  const directory = useStrategies();
  const strategies = useMemo(() => listedStrategies(directory.data?.strategies || []), [directory.data]);
  const loading = directory.updating || (!directory.data && !directory.error);
  const error = directory.error;
  const [detail, setDetail] = useState(focus);
  const [busy, setBusy] = useState(false);
  const [actionMsg, setActionMsg] = useState(null);
  const [reloads, setReloads] = useState(0);
  // Above the detail view's early return: hooks must run on every render (React #300).
  const mode = useAccountMode();
  const ready = strategies.filter((s) => s.ready && !s.archived);
  const records = useStrategyRecords(ready.map((s) => s.key), reloads);

  // Explicit reloads (Refresh, after on/off) bypass the cache.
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
        initialView={detail.view}
        focusCap={Boolean(detail.focusCap)}
        summary={strategies.find((s) => s.key === detail.key) || null}
        sessionDate={directory.data?.session_date || null}
        record={records[detail.key]}
        onOpenAllocation={onOpenAllocation}
        onOpenPositions={onOpenPositions}
        onBack={() => {
          setDetail(null);
          // Reuses the cached summary when it is fresh; refreshes behind it otherwise.
          directory.refresh().catch(() => {});
        }}
      />
    );

  const archive = strategies.filter((s) => s.archived);
  const placeholders = strategies.filter((s) => !s.ready);
  const on = ready.filter(isOn);
  const executions = executionsOf(ready);

  // On = start (api.activate); Off = the existing pause (api.stop).
  const setOn = async (s, turnOn) => {
    setBusy(true);
    setActionMsg(null);
    try {
      const result = await (turnOn ? api.activate(s.key) : api.stop(s.key));
      const done = turnOn ? `${s.name} turned on` : `${s.name}: ${pausedText(result)}`;
      // A note means it isn't as simple as "paused": an open session nobody here manages.
      setActionMsg(result?.note ? { tone: "warn", text: `${done}. ${result.note}` } : { tone: "ok", text: done });
      await load();
    } catch (e) {
      setActionMsg({ tone: "error", text: turnOn ? `Could not turn on ${s.name}: ${e.message}` : `${s.name}: NOT confirmed as paused: ${e.message}` });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="strategies-tab">
      <header className="strat-head">
        <div>
          <h1>Strategies</h1>
          <p className="strat-lede">
            {!directory.data || error ? "How each strategy trades, whether it's on, how big it trades and how it has done" : [
              `${on.length} of ${countedStrategies(ready).length} on`,
              executions.length ? executions.join(" · ") : brokerLabel(mode),
            ].filter(Boolean).join(" · ")}
            {onOpenPositions && <> · Live positions are on <button className="strat-inline-link" onClick={onOpenPositions}>Positions</button></>}
          </p>
        </div>
        <div className="strat-session">
          <button className="btn strat-refresh" onClick={load} disabled={loading} aria-label="Refresh strategies">
            {loading ? (directory.data ? "Updating…" : "Refreshing…") : "Refresh"}
          </button>
        </div>
      </header>
      {error && <div className="banner error" role="alert">Could not load strategies: {error}</div>}
      {actionMsg && <div className={"banner " + actionMsg.tone} role={actionMsg.tone === "ok" ? "status" : "alert"}>{actionMsg.text}</div>}

      <section className="sr-cards" aria-label="Strategies">
        {loading && !strategies.length ? (
          <div className="card empty" role="status">Loading strategies…</div>
        ) : !ready.length ? (
          <div className="card empty">{error ? "Strategy data is unavailable. Try Refresh." : "No strategies are ready yet."}</div>
        ) : (
          ready.map((s) => (
            <StrategyListCard
              key={s.key}
              s={s}
              record={records[s.key]}
              busy={busy}
              onTurnOn={() => setOn(s, true)}
              onTurnOff={() => setOn(s, false)}
              onDetails={() => openStrategy(s.key, "rules")}
              onEditCap={() => openStrategy(s.key, "rules", true)}
              onOpenPositions={onOpenPositions}
            />
          ))
        )}
        {/* Display only, outside every count, until the server lists the real strategy. */}
        {ready.length > 0 && showRangeEdgeCard(directory.data) && <RangeEdgeCard onOpenBacktests={onOpenBacktests} />}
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
              <button className="strat-report-link" onClick={() => openStrategy(s.key, "performance")}>Session history</button>
              {s.has_backtest_reports && (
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
