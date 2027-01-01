// Strategies, in this order: Pause for what is on, what the strategies really made, each
// strategy with its rules and its backtest, and the backtests nothing trades. Today's
// positions live on Positions; the account's balances on Overview.
import { useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api.js";
import { useStrategies, useStrategyRecords } from "../hooks/useStrategies.js";
import { useComparison } from "../hooks/useComparison.js";
import BacktestsTab from "./BacktestsTab.jsx";
import BackToStrategies from "./BackToStrategies.jsx";
import { PartBoundary } from "./ErrorBoundary.jsx";
import RunningNow from "./onepage/RunningNow.jsx";
import YourAccount from "./onepage/YourAccount.jsx";
import { BacktestFull, Missing, OtherBacktests } from "./onepage/Backtest.jsx";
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


const ALL = "all";
// ?backtests=all, or one backtest's id, while such a page is open.
function showAddress(id) {
  const put = (value) => {
    const url = new URL(window.location.href);
    if (value) url.searchParams.set("backtests", value);
    else url.searchParams.delete("backtests");
    window.history.replaceState(window.history.state, "", url);
  };
  put(id);
  return () => put(null);
}

export default function StrategiesTab({ focus, onFocusHandled, onOpenAllocation, onOpenPositions }) {
  // Shared with Overview: cached data shows at once, a refresh runs behind it.
  const directory = useStrategies();
  const strategies = useMemo(() => listedStrategies(directory.data?.strategies || []), [directory.data]);
  const loading = directory.updating || (!directory.data && !directory.error);
  const error = directory.error;
  const [detail, setDetail] = useState(focus);
  // By strategy: "start" or "pause" while it waits. One never locks another, and a start that
  // gets no answer never locks Pause: the server lets a pause win.
  const [busy, setBusy] = useState({});
  const last = useRef({});
  const [actionMsg, setActionMsg] = useState(null);
  const [reloads, setReloads] = useState(0);
  const [asked, setAsked] = useState(0); // Refresh pressed: also reads every day of the results again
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
  const comparison = useComparison();
  // A page opened from the list starts at its top, and so does the list again.
  const at = detail ? `${detail.key}:${detail.compare || ""}` : "";
  const before = useRef(at);
  useEffect(() => {
    if (before.current !== at) window.scrollTo(0, 0);
    before.current = at;
  }, [at]);
  const compare = detail?.compare;
  useEffect(() => (compare ? showAddress(compare) : undefined), [compare]);
  const records = useStrategyRecords(ready.map((s) => s.key), reloads);

  // Explicit reloads (Refresh, after on/off) bypass the cache.
  const load = ({ all = false } = {}) => {
    setReloads((n) => n + 1);
    if (all) setAsked((n) => n + 1);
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

  const back = () => {
    setDetail(null);
    // Reuses the cached summary when it is fresh; refreshes behind it otherwise.
    directory.refresh().catch(() => {});
  };
  const appRows = directory.data ? strategies : null;

  if (compare === ALL) return <BacktestsTab state={comparison} appRows={appRows} onBack={back} />;
  if (compare) {
    const data = comparison.data?.status === "published" ? comparison.data : null;
    const one = data?.strategies.find((s) => s.strategy === compare);
    return (
      <div className="strategy-detail">
        <BackToStrategies onBack={back} />
        <h1>{one?.name || "Backtest"}</h1>
        <p className="sd-meta">A backtest on past prices. Nothing on this page trades.</p>
        {one ? <BacktestFull strategy={one} data={data} /> : data ? <p className="op-sub">There is no backtest with this name.</p> : <Missing state={comparison} />}
      </div>
    );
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
        backtests={comparison}
        onBack={back}
      />
    );

  const archive = strategies.filter((s) => s.archived);
  const placeholders = strategies.filter((s) => !s.ready);
  const on = ready.filter(isOn);
  const executions = executionsOf(ready);

  // On = start (api.activate); Off = the existing pause (api.stop), whose answer stands on the card.
  const setOn = async (s, turnOn) => {
    const turn = (last.current[s.key] || 0) + 1;
    last.current[s.key] = turn;
    const latest = () => last.current[s.key] === turn;
    setBusy((b) => ({ ...b, [s.key]: turnOn ? "start" : "pause" }));
    setActionMsg(null);
    try {
      if (turnOn) {
        const result = await api.activate(s.key);
        if (!latest()) return; // paused meanwhile: that answer stands
        dropNotice(s.key);
        setActionMsg(result?.note ? { tone: "warn", text: `${s.name} turned on. ${result.note}` } : { tone: "ok", text: `${s.name} turned on` });
      } else {
        await pauseStrategy(s.key, api.stop);
      }
      // A list that doesn't answer mustn't keep the buttons locked.
      await within(load(), 5000).catch(() => {});
    } catch (e) {
      if (latest()) setActionMsg({ tone: "error", text: `Could not turn on ${s.name}: ${e.message}` });
    } finally {
      if (latest()) setBusy((b) => ({ ...b, [s.key]: null }));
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
          <button className="btn strat-refresh" onClick={() => load({ all: true })} disabled={loading} aria-label="Refresh strategies">
            {loading ? (directory.data ? "Updating…" : "Refreshing…") : "Refresh"}
          </button>
        </div>
      </header>
      {error && <div className="banner error" role="alert">Could not load strategies: {error}</div>}
      {actionMsg && <div className={"banner " + actionMsg.tone} role={actionMsg.tone === "ok" ? "status" : "alert"}>{actionMsg.text}</div>}

      <PartBoundary name="Running now">
        <RunningNow strategies={ready} loaded={Boolean(directory.data)} error={error || directory.behind} busy={busy} onPause={(s) => setOn(s, false)} />
      </PartBoundary>
      <PartBoundary name="Your account">
        <YourAccount strategies={directory.data ? ready : null} listFailed={Boolean(error)} reload={asked} />
      </PartBoundary>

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
              busy={busy[s.key] === "pause" || (busy[s.key] === "start" && !isOn(s))}
              reload={reloads}
              onTurnOn={() => setOn(s, true)}
              onTurnOff={() => setOn(s, false)}
              onDetails={() => openStrategy(s.key, "rules")}
              onEditCap={() => openStrategy(s.key, "rules", true)}
              onEditLimit={() => openStrategy(s.key, "rules", "both")}
              onOpenPositions={onOpenPositions}
              live={live}
              backtests={comparison}
              onOpenBacktest={() => openStrategy(s.key, "backtests")}
            />
          ))
        )}
      </section>

      <PartBoundary name="The other backtests">
        <OtherBacktests state={comparison} appRows={appRows} onOpen={(id) => setDetail({ compare: id })} onCompare={() => setDetail({ compare: ALL })} />
      </PartBoundary>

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
