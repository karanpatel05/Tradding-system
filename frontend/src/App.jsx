import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";
import { useSnapshot } from "./hooks/useWebSocket.js";
import BrandLogo from "./components/BrandLogo.jsx";
import ChartWorkspace from "./components/charts/ChartWorkspace.jsx";
import Dashboard from "./components/Dashboard.jsx";
import PositionsTab from "./components/PositionsTab.jsx";
import StrategiesTab from "./components/StrategiesTab.jsx";
import AllocationTab from "./components/AllocationTab.jsx";
import CalendarTab from "./components/CalendarTab.jsx";
import ApiTab from "./components/ApiTab.jsx";
import ConnectionBanner from "./components/ConnectionBanner.jsx";
import { AppBoundary, PartBoundary, TabBoundary } from "./components/ErrorBoundary.jsx";
import StrategyNotices from "./components/StrategyNotices.jsx";
import ModeBadge from "./components/ModeBadge.jsx";
import { LogoutButton } from "./components/SessionGate.jsx";
import SystemDot from "./components/SystemDot.jsx";
import { accountState } from "./components/accountData.js";
import PriceFeedBanner from "./components/PriceFeedBanner.jsx";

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

// A display error stays where it happened: one tab, one small part, or at worst this whole
// frame.
export default function App() {
  return <AppBoundary><Shell /></AppBoundary>;
}

function Shell() {
  const [auth, setAuth] = useState(null); // null = loading
  const [strategyFocus, setStrategyFocus] = useState(() => {
    const params = new URLSearchParams(window.location.search);
    const key = params.get("strategy") || params.get("backtest") || params.get("backtests");
    if (!key || !/^[a-z0-9_]+$/.test(key)) return null;
    return params.get("strategy") ? { key, view: "overview" } : params.get("backtest") ? { key, view: "backtests" } : { compare: key };
  });
  const [tab, setTab] = useState(strategyFocus ? "Strategies" : "Dashboard");
  // "Strategies" in the menu always leads to the list, also from a page opened from it.
  const [lists, setLists] = useState(0);
  const open = (key) => {
    if (key === "Strategies" && tab === key) {
      setLists((n) => n + 1);
      window.scrollTo(0, 0);
    }
    setTab(key);
  };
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
          const read = accountState(d);
          setAcct(read.account);
          setAccountError(read.error);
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
          aria-current={key === tab ? "page" : undefined} onClick={() => open(key)}>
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
            <BrandLogo />
          </div>

          <div className="workspace-label">Trading workspace</div>
          {navigation}

          <div className="sidebar-foot">
            <PartBoundary name="System status"><SystemDot feedConnected={connected && auth.connected} onOpen={() => setTab("Dashboard")} /></PartBoundary>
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
              Operator console <PartBoundary name="Account mode"><ModeBadge /></PartBoundary>
            </div>}
            <div className="operator-tools">
              {chartOpen && <PartBoundary name="Account mode"><ModeBadge /></PartBoundary>}
              {chartOpen && (
                <span className="small muted">
                  <span className={connected && auth.connected ? "dot live" : "dot"} />{" "}
                  {connected && auth.connected ? "Feed connected" : "Feed offline"}
                </span>
              )}
              {chartOpen && !auth.connected && (
                <button className="btn ghost" disabled={connecting} onClick={connect}>
                  {connecting ? "Connecting…" : "Connect market data"}
                </button>
              )}
              {chartOpen && <PartBoundary name="Full screen"><ChartFullscreen /></PartBoundary>}
              <LogoutButton />
            </div>
          </header>
          <PartBoundary name="The connection status"><ConnectionBanner auth={auth} /></PartBoundary>
          <PartBoundary name="The price notice"><PriceFeedBanner /></PartBoundary>
          <PartBoundary name="Strategy notices"><StrategyNotices /></PartBoundary>
          <main className="main" id="workspace" tabIndex={-1}>
            {!chartOpen && <div className="workspace-breadcrumb">
              Workspace / {NAV_LABELS[tab]}
            </div>}
            <TabBoundary key={`${tab}-${lists}`} name={NAV_LABELS[tab]} pause={tab === "Strategies"}>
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
                onOpenPositions={() => setTab("Positions")}
                onNavigate={setTab}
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
                onOpenPositions={() => setTab("Positions")}
              />
            )}
            {tab === "Allocation" && <AllocationTab />}
            {tab === "Journal" && <CalendarTab />}
            {tab === "API" && <ApiTab onChange={refresh} />}
            </TabBoundary>
          </main>
        </div>
      </div>
    </>
  );
}
