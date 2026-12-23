import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { useSnapshot } from "./hooks/useWebSocket.js";
import ChartWorkspace from "./components/charts/ChartWorkspace.jsx";
import Dashboard from "./components/Dashboard.jsx";
import PositionsTab from "./components/PositionsTab.jsx";
import StrategiesTab from "./components/StrategiesTab.jsx";
import AllocationTab from "./components/AllocationTab.jsx";
import CalendarTab from "./components/CalendarTab.jsx";
import ApiTab from "./components/ApiTab.jsx";
import ConnectionBanner from "./components/ConnectionBanner.jsx";
import StrategyNotices from "./components/StrategyNotices.jsx";
import KillSwitch from "./components/KillSwitch.jsx";
import ModeBadge from "./components/ModeBadge.jsx";
import { LogoutButton } from "./components/SessionGate.jsx";
import DataBrokerChips from "./components/DataBrokerChips.jsx";

// Minimal stroke icons — keeps the sidebar crisp without an icon dependency.
const Icon = ({ name }) => {
  const paths = {
    Chart: "M3 3h2v16h16v2H3V3zm4 11 4-5 4 2 5-7 2 1-6 9-4-2-4 5z",
    Dashboard: "M3 13h8V3H3v10zm0 8h8v-6H3v6zm10 0h8V11h-8v10zm0-18v6h8V3h-8z",
    Positions: "M4 5h16v2H4V5zm0 6h16v2H4v-2zm0 6h10v2H4v-2z",
    Strategies: "M13 2L3 14h7l-1 8 10-12h-7l1-8z",
    Allocation: "M11 2v9H2a10 10 0 0 1 9-9zm2 0a10 10 0 0 1 9 9h-9V2zM2 13h9v9a10 10 0 0 1-9-9zm11 0h9a10 10 0 0 1-9 9v-9z",
    Journal: "M7 2h10a2 2 0 012 2v16l-7-3-7 3V4a2 2 0 012-2z",
    API: "M12.65 10A6 6 0 1 0 7 14h.65l4.35 4.35V21h3v-3h3v-3h2v-5h-7.35zM7 12a2 2 0 1 1 0-4 2 2 0 0 1 0 4z",
  };
  return (
    <svg
      viewBox="0 0 24 24"
      width="20"
      height="20"
      fill="currentColor"
      aria-hidden="true"
    >
      <path d={paths[name]} />
    </svg>
  );
};

const NAV_LABELS = {
  Dashboard: "Overview",
  Positions: "Positions",
  Chart: "Chart",
  Strategies: "Strategies",
  Allocation: "Allocation",
  Journal: "Journal",
  API: "Connections",
};

function ChartFullscreen() {
  const [active, setActive] = useState(Boolean(document.fullscreenElement));
  const [error, setError] = useState("");
  const enteredHere = useRef(false);
  useEffect(() => {
    const sync = () => {
      setActive(Boolean(document.fullscreenElement));
      if (!document.fullscreenElement) enteredHere.current = false;
    };
    document.addEventListener("fullscreenchange", sync);
    return () => {
      document.removeEventListener("fullscreenchange", sync);
      if (enteredHere.current && document.fullscreenElement) document.exitFullscreen().catch(() => {});
    };
  }, []);
  if (!document.fullscreenEnabled) return null;
  const label = active ? "Exit full screen" : "Enter full screen";
  async function toggle() {
    setError("");
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
      else {
        // Chart menus and dialogs portal into the document body.
        await document.documentElement.requestFullscreen();
        enteredHere.current = true;
      }
    } catch {
      setError("Full screen is unavailable in this window.");
    }
  }
  return <>
    <button className="chart-fullscreen" type="button" aria-label={label} title={label} onClick={toggle}>
      <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true">
        <path d={active ? "M9 3v6H3m12-6v6h6M3 15h6v6m6 0v-6h6" : "M3 9V3h6m6 0h6v6M3 15v6h6m6 0h6v-6"} />
      </svg>
    </button>
    {error && <span role="status">{error}</span>}
  </>;
}

export default function App() {
  const [auth, setAuth] = useState(null); // null = loading
  const [strategyFocus, setStrategyFocus] = useState(() => {
    const params = new URLSearchParams(window.location.search);
    const key = params.get("strategy") || params.get("backtest");
    return key && /^[a-z0-9_]+$/.test(key)
      ? { key, view: params.get("strategy") ? "overview" : "backtests" } : null;
  });
  const [tab, setTab] = useState(strategyFocus ? "Strategies" : "Dashboard");
  const [connecting, setConnecting] = useState(false);
  const [acct, setAcct] = useState(null);
  const [accountError, setAccountError] = useState(null);
  useEffect(() => {
    let alive = true;
    const load = () =>
      api
        .account()
        .then((d) => {
          if (!alive) return;
          setAcct(d.account && typeof d.account === "object" ? d.account : d);
          setAccountError(null);
        })
        .catch((e) => {
          if (alive) {
            setAcct(null);
            setAccountError(e.message);
          }
        });
    load();
    const id = setInterval(load, 60000);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, []);

  const refresh = useCallback(async () => {
    try {
      setAuth(await api.authStatus());
    } catch {
      setAuth({ connected: false });
    }
  }, []);

  useEffect(() => {
    refresh();
    const id = setInterval(refresh, 5000); // keep connection state live across the app
    return () => clearInterval(id);
  }, [refresh]);

  // Auto-connect once on page load if not already connected. The backend supervisor
  // keeps retrying after this, so the frontend never loops connect().
  const kickedRef = useRef(false);
  useEffect(() => {
    if (kickedRef.current || auth === null) return;
    if (!auth.connected) {
      kickedRef.current = true;
      api
        .connect()
        .catch(() => {})
        .finally(refresh);
    }
  }, [auth, refresh]);

  // Connect the live feed only once Tastytrade is verified.
  const { snapshot, connected } = useSnapshot(auth?.connected);

  if (auth === null) {
    return <div className="boot">Loading…</div>;
  }

  // Connect directly from the sidebar. Only fall back to the API tab if the
  // connection fails, so the user can read the error detail there.
  const connect = async () => {
    setConnecting(true);
    try {
      const res = await api.connect();
      if (!res?.connected) setTab("API");
    } catch {
      setTab("API");
    } finally {
      setConnecting(false);
      refresh();
    }
  };

  const chartOpen = tab === "Chart";
  const navigation = (
    <nav className="nav" aria-label="Main navigation">
      {Object.entries(NAV_LABELS).map(([key, label]) => (
        <button key={key} title={label} aria-label={label}
          className={key === tab ? "nav-item active" : "nav-item"}
          aria-current={key === tab ? "page" : undefined} onClick={() => setTab(key)}>
          <Icon name={key} /><span>{label}</span>
        </button>
      ))}
    </nav>
  );
  return (
    <>
      <a className="skip-link" href="#workspace">
        Skip to workspace
      </a>
      <div className={chartOpen ? "layout layout-chart" : "layout"}>
        {!chartOpen && <aside className="sidebar">
          <div className="brand">
            <span className="brand-mark" aria-hidden="true">
              <svg viewBox="0 0 20 20">
                <rect x="3" y="9" width="3" height="8" rx="1" fill="#a5b4fc" />
                <rect x="8.5" y="4" width="3" height="13" rx="1" fill="#fafafa" />
                <rect x="14" y="7" width="3" height="10" rx="1" fill="#71717a" />
              </svg>
            </span>
            <span className="brand-text">
              Trading<span className="brand-accent">System</span>
            </span>
          </div>

          <div className="workspace-label">Trading workspace</div>
          {navigation}

          <div className="side-foot">
            <div className="avatar">
              {(acct?.account || "T").replace(/[^A-Za-z0-9]/g, "").slice(-1) ||
                "T"}
            </div>
            <div className="side-foot-meta">
              <div className="side-foot-acct">{acct?.account || "—"}</div>
              <div className="side-foot-nl num">
                {acct?.net_liquidation != null
                  ? `$${Number(acct.net_liquidation).toLocaleString()}`
                  : "—"}
              </div>
            </div>
            <span
              className={`dot ${auth?.connected ? "on" : ""}`}
              title={
                auth?.connected ? "Tastytrade verified" : "Tastytrade not verified"
              }
            />
          </div>

          <div className="sidebar-foot">
            <div className="feed-state">
              <span className={connected ? "dot live" : "dot"} />
              <span className="muted small">
                {connected
                  ? "Live feed"
                  : auth.connected
                    ? "Connecting…"
                    : "Not connected"}
              </span>
            </div>
            {!auth.connected && (
              <button
                className="btn ghost full"
                disabled={connecting}
                onClick={connect}
              >
                {connecting ? "Connecting…" : "Connect market data"}
              </button>
            )}
          </div>
        </aside>}

        <div className="operator-workspace">
          <header className="operator-toolbar">
            {chartOpen ? navigation : <div className="operator-title">
              Operator console <ModeBadge />
            </div>}
            <div className="operator-tools">
              {chartOpen && <ModeBadge />}
              <span className="small muted">
                <span
                  className={connected && auth.connected ? "dot live" : "dot"}
                />{" "}
                {connected && auth.connected
                  ? "Feed connected"
                  : "Feed offline"}
              </span>
              {chartOpen && !auth.connected && (
                <button className="btn ghost" disabled={connecting} onClick={connect}>
                  {connecting ? "Connecting…" : "Connect market data"}
                </button>
              )}
              {chartOpen && <ChartFullscreen />}
              <KillSwitch />
              <LogoutButton />
            </div>
          </header>
          <ConnectionBanner auth={auth} />
          <StrategyNotices />
          <main className="main" id="workspace" tabIndex={-1}>
            {!chartOpen && <div className="workspace-breadcrumb">
              Workspace / {NAV_LABELS[tab]}
            </div>}
            {tab === "Chart" && (
              <ChartWorkspace
                account={acct}
                accountError={accountError}
              />
            )}
            {tab === "Dashboard" && (
              <Dashboard
                snapshot={snapshot}
                account={acct}
                accountError={accountError}
                feedConnected={connected && auth.connected}
                auth={auth}
                onConnections={() => setTab("API")}
                onOpenStrategies={() => setTab("Strategies")}
                onOpenAllocation={() => setTab("Allocation")}
                onOpenPositions={() => setTab("Positions")}
                onOpenStrategy={(key) => {
                  setStrategyFocus({ key, view: "overview" });
                  setTab("Strategies");
                }}
              />
            )}
            {tab === "Positions" && (
              <PositionsTab onOpenStrategy={(key) => {
                setStrategyFocus({ key, view: "overview" });
                setTab("Strategies");
              }} />
            )}
            {tab === "Strategies" && (
              <StrategiesTab
                focus={strategyFocus}
                onFocusHandled={() => setStrategyFocus(null)}
                onOpenAllocation={() => setTab("Allocation")}
              />
            )}
            {tab === "Allocation" && <AllocationTab />}
            {tab === "Journal" && <CalendarTab />}
            {tab === "API" && <ApiTab onChange={refresh} />}
            {!chartOpen && <footer className="operator-footer">
              <span>TradingSystem</span>
              <DataBrokerChips />
            </footer>}
          </main>
        </div>
      </div>
    </>
  );
}
