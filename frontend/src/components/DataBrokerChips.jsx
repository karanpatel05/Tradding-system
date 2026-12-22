import { useEffect, useState } from "react";
import { api } from "../api.js";
import { brokerLabel, brokerStatus, liveOrdersOf } from "./accountMode.js";
import { useAccountMode } from "../hooks/useAccountMode.js";

// Dashboard header chips separating the two health signals that used to be conflated:
// Data (which market-data source is actually serving) and Broker (orders), plus the
// order-routing mode (Simulated vs Alpaca paper — the ENABLE_LIVE_ORDERS master gate).
const DATA_LABEL = { tastytrade: "Tastytrade" };

export default function DataBrokerChips() {
  const [tt, setTt] = useState(null);
  const [alp, setAlp] = useState(null);
  const [health, setHealth] = useState(null);
  const mode = useAccountMode();

  useEffect(() => {
    const load = () => {
      api
        .ttStatus()
        .then(setTt)
        .catch(() => setTt(null));
      api
        .alpacaStatus()
        .then(setAlp)
        .catch(() => setAlp(null));
      api
        .orderRouting()
        .then(setHealth)
        .catch(() => setHealth(null));
    };
    load();
    const id = setInterval(load, 10000);
    return () => clearInterval(id);
  }, []);

  const dataTone =
    tt == null
      ? "idle"
      : tt.serving === "tastytrade"
        ? "live"
        : tt.configured
          ? "idle"
          : "down";
  const dataText =
    tt == null
      ? "…"
      : tt.serving === "tastytrade"
        ? DATA_LABEL[tt.serving]
        : tt.configured
          ? "Tastytrade · idle"
          : "not configured";

  // Writes are locked to the exact host of the account mode; any other base URL refuses orders.
  const broker = brokerStatus(alp, mode);

  const liveOrders = liveOrdersOf(health);

  return (
    <div className="src-chips">
      <span className={`pill tiny ${dataTone}`}>Data: {dataText}</span>
      <span className={`pill tiny ${broker.tone}`}>
        Broker: {broker.text}
      </span>
      <span className={`pill tiny ${liveOrders ? "down" : "idle"}`}>
        Orders:{" "}
        {liveOrders == null ? "Unknown" : liveOrders ? brokerLabel(mode) : "Simulated"}
      </span>
    </div>
  );
}
