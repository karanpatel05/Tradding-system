// Strategies: how each strategy trades, whether it's on, how big it trades and how it has
// done (one home per figure). Today's positions and P&L live on Positions; the account's
// figures on Overview.
import { useEffect, useMemo, useState } from "react";
import { api } from "../api.js";
import { useStrategies, useStrategyRecords } from "../hooks/useStrategies.js";
import StrategyDetail from "./StrategyDetail.jsx";
import StrategyListCard from "./StrategyListCard.jsx";
import { listedStrategies } from "./strategyData.js";
import { isOn } from "./strategySwitch.js";
import { dropNotice, pauseStrategy, within } from "./pauseNotice.js";
import { disagree } from "./contracts.js";
import { countedStrategies, executionsOf, isQqqSpread, mayHold } from "./rangeEdge.js";
import { useLiveStrategyPositions } from "./LiveStrategyPositions.jsx";
import { useAccountMode } from "../hooks/useAccountMode.js";
import { brokerLabel } from "./accountMode.js";
import "./strategies.css";
import "./strategies-redesign.css";


export default function StrategiesTab({ focus, onFocusHandled, onOpenAllocation, onOpenPositions }) {
  // Shared with Overview: cached data shows at once, a refresh runs behind it.
  const directory = useStrategies();
  const strategies = useMemo(() => listedStrategies(directory.data?.strategies || []), [directory.data]);
  const loading = directory.updating || (!directory.data && !directory.error);
  const error = directory.error;
  const [detail, setDetail] = useState(focus);
  const [busy, setBusy] = useState({}); // by strategy: one that waits never locks another
  const [actionMsg, setActionMsg] = useState(null);
  const [reloads, setReloads] = useState(0);
  // Above the detail view's early return: hooks must run on every render (React #300).
  const mode = useAccountMode();
  const ready = strategies.filter((s) => s.ready && !s.archived);
  // What the QQQ strategies hold, read while one of them is on or may hold something.
  const live = useLiveStrategyPositions(ready.some(mayHold), directory.data?.session_date);
  // The list is read less often than the contracts. When they don't agree, read it again,
  // at most every 10 seconds.
  const outOfStep = !live.error && ready.some((s) => isQqqSpread(s.key) && s.holdings
    && disagree(s.holdings.open_legs, live.snapshot?.strategies?.[s.key]?.positions));
  const refreshList = directory.refresh;
  useEffect(() => {
    if (!outOfStep) return undefined;
    const again = () => refreshList({ force: true }).catch(() => {});
    again();
    const id = setInterval(again, 10000);
    return () => clearInterval(id);
  }, [outOfStep, refreshList]);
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
        focusCap={detail.focusCap}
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

  // On = start (api.activate); Off = the existing pause (api.stop), whose answer stands on the card.
  const setOn = async (s, turnOn) => {
    setBusy((b) => ({ ...b, [s.key]: true }));
    setActionMsg(null);
    try {
      if (turnOn) {
        const result = await api.activate(s.key);
        dropNotice(s.key);
        setActionMsg(result?.note ? { tone: "warn", text: `${s.name} turned on. ${result.note}` } : { tone: "ok", text: `${s.name} turned on` });
      } else {
        await pauseStrategy(s.key, api.stop);
      }
      // A list that doesn't answer mustn't keep the buttons locked.
      await within(load(), 5000).catch(() => {});
    } catch (e) {
      setActionMsg({ tone: "error", text: `Could not turn on ${s.name}: ${e.message}` });
    } finally {
      setBusy((b) => ({ ...b, [s.key]: false }));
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
              busy={Boolean(busy[s.key])}
              reload={reloads}
              onTurnOn={() => setOn(s, true)}
              onTurnOff={() => setOn(s, false)}
              onDetails={() => openStrategy(s.key, "rules")}
              onEditCap={() => openStrategy(s.key, "rules", true)}
              onEditLimit={() => openStrategy(s.key, "rules", "both")}
              onOpenPositions={onOpenPositions}
              live={live}
            />
          ))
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
