import { useEffect, useState } from "react";
import { api } from "../api.js";
import { brokerLabel } from "./accountMode.js";
import { useAccountMode } from "../hooks/useAccountMode.js";

// Broker tab: Alpaca paper is the broker (orders, account); Tastytrade is market data
// only. Shows probe-verified connection state and read-only Tastytrade and Alpaca API status
// (masked Alpaca account). No credentials are entered here — they live in backend/.env only.
export default function ApiTab({ onChange }) {
  const [info, setInfo] = useState(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState(null);

  const load = async () => {
    try {
      setInfo(await api.authStatus());
    } catch (e) {
      setErr(e.message);
    }
  };
  useEffect(() => {
    load();
    const id = setInterval(load, 5000); // keep the badge live
    return () => clearInterval(id);
  }, []);

  // Status only — credentials live in backend/.env and are never entered or shown here.
  const [tt, setTt] = useState(null);
  const [ttChecking, setTtChecking] = useState(false);
  const loadTt = (probe) =>
    api
      .ttStatus(probe)
      .then(setTt)
      .catch(() => {});
  const testTt = async () => {
    setTtChecking(true);
    try {
      await loadTt(true);
      onChange?.();
    } finally {
      setTtChecking(false);
    }
  };

  const [alpaca, setAlpaca] = useState(null);
  const [alpacaChecking, setAlpacaChecking] = useState(false);
  const loadAlpaca = (probe) =>
    api
      .alpacaStatus(probe)
      .then(setAlpaca)
      .catch(() => {});
  const testAlpaca = async () => {
    setAlpacaChecking(true);
    try {
      await loadAlpaca(true);
    } finally {
      setAlpacaChecking(false);
    }
  };

  useEffect(() => {
    loadTt();
    loadAlpaca();
    const id = setInterval(() => {
      loadTt();
      loadAlpaca();
    }, 30000);
    return () => clearInterval(id);
  }, []);

  const mode = useAccountMode();

  const reprobe = async () => {
    setErr(null);
    setBusy(true);
    try {
      const res = await api.connect(); // forces a fresh Tastytrade probe
      setInfo(res);
      if (!res.connected)
        setErr(res.detail || "Tastytrade credentials not verified.");
      onChange?.();
    } catch (e) {
      setErr(e.message || "Probe failed");
    } finally {
      setBusy(false);
    }
  };

  const connected = !!info?.connected;
  const money = (n) =>
    n == null
      ? "—"
      : `$${Number(n).toLocaleString(undefined, { maximumFractionDigits: 2 })}`;

  return (
    <div className="api-page">
      <header className="page-head">
        <div>
          <h1>Connections</h1>
          <p className="page-description">
            Your broker, market data and execution services in one place.
          </p>
        </div>
      </header>
      <div className="connections-grid">
        <section className="card">
          <div className="card-head">
            <h2>Market data — Tastytrade</h2>
            <span className={`mode-badge ${connected ? "live" : "disabled"}`}>
              {info == null ? "Unknown" : connected ? "Ready" : "Disconnected"}
            </span>
          </div>
          <p className="muted">
            Tastytrade supplies market data only. Orders and account balances
            come from your Alpaca account (see below).
          </p>
          <div className="deploy-grid" style={{ marginTop: 12 }}>
            <div>
              <div className="stat-label">Source</div>
              <div className="stat-value">Tastytrade</div>
            </div>
            <div>
              <div className="stat-label">Status</div>
              <div className={`stat-value ${connected ? "pos" : "neg"}`}>
                {connected ? "Verified" : "Not verified"}
              </div>
            </div>
          </div>
          {err && (
            <div className="banner error" style={{ marginTop: 10 }}>
              {err}
            </div>
          )}
          {!connected && (
            <div className="cred-row" style={{ marginTop: 12 }}>
              <button className="btn primary" disabled={busy} onClick={reprobe}>
                {busy ? "Checking…" : "Re-check connection"}
              </button>
            </div>
          )}
        </section>

        <section className="card">
          <div className="card-head">
            <h2>Tastytrade API</h2>
            <span
              className={`mode-badge ${
                tt?.probe === "ok"
                  ? "live"
                  : tt?.probe
                    ? "danger"
                    : tt?.configured
                      ? "warn"
                      : "disabled"
              }`}
            >
              {tt?.probe === "ok"
                ? "Connected ✓"
                : tt?.probe
                  ? "Rejected"
                  : tt?.configured
                    ? "Configured (unverified)"
                    : "Not configured"}
            </span>
          </div>
          <div className="deploy-grid" style={{ marginTop: 8 }}>
            <div>
              <div className="stat-label">Credentials</div>
              <div className="stat-value">
                {tt == null ? "—" : tt.configured ? "Set in .env" : "Missing"}
              </div>
            </div>
            <div>
              <div className="stat-label">Data serving</div>
              <div className="stat-value">
                {tt?.serving === "tastytrade" ? "Tastytrade" : "idle"}
              </div>
            </div>
          </div>
          {tt?.probe && tt.probe !== "ok" && (
            <div className="banner error" style={{ marginTop: 10 }}>
              Tastytrade: {tt.probe}
            </div>
          )}
          <p className="muted small">
            Credentials are read from <code>TT_PROVIDER_SECRET</code> /{" "}
            <code>TT_REFRESH_TOKEN</code> in <code>backend/.env</code> (restart
            the backend after editing).
          </p>
          <button className="btn ghost" disabled={ttChecking} onClick={testTt}>
            {ttChecking ? "Checking…" : "Test connection"}
          </button>
        </section>

        <section className="card">
          <div className="card-head">
            <h2>Alpaca API · {brokerLabel(mode)}</h2>
            <span
              className={`mode-badge ${
                alpaca?.status === "ok"
                  ? "live"
                  : alpaca?.status === "rejected" || alpaca?.status === "error"
                    ? "danger"
                    : "disabled"
              }`}
            >
              {alpaca?.status === "ok"
                ? "Connected ✓"
                : alpaca?.status === "rejected"
                  ? "Rejected"
                  : alpaca?.status === "error"
                    ? "Error"
                    : alpaca
                      ? "Not configured"
                      : "—"}
            </span>
          </div>
          <div className="deploy-grid" style={{ marginTop: 8 }}>
            <div>
              <div className="stat-label">Account</div>
              <div className="stat-value">{alpaca?.account || "—"}</div>
            </div>
            <div>
              <div className="stat-label">Status</div>
              <div className="stat-value">{alpaca?.account_status || "—"}</div>
            </div>
            <div>
              <div className="stat-label">Equity</div>
              <div className="stat-value">{money(alpaca?.equity)}</div>
            </div>
            <div>
              <div className="stat-label">Buying power</div>
              <div className="stat-value">{money(alpaca?.buying_power)}</div>
            </div>
          </div>
          {alpaca?.detail && (
            <div className="banner error" style={{ marginTop: 10 }}>
              Alpaca: {alpaca.detail}
            </div>
          )}
          <p className="muted small">
            Alpaca supplies order execution and account balances. Keys are read
            from <code>APCA_API_KEY_ID</code> / <code>APCA_API_SECRET_KEY</code>{" "}
            in <code>backend/.env</code>.
          </p>
          <button
            className="btn ghost"
            disabled={alpacaChecking}
            onClick={testAlpaca}
          >
            {alpacaChecking ? "Checking…" : "Test connection"}
          </button>
        </section>
      </div>
    </div>
  );
}
