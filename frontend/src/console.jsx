// The dashboard's page: the session check, then the login screen or the dashboard.
import React from "react";
import ReactDOM from "react-dom/client";
import "./fonts/fonts.css";
import LoadOperator from "./components/LoadOperator.jsx";
import SessionGate from "./components/SessionGate.jsx";
import StaleBuildBanner from "./components/StaleBuildBanner.jsx";

// Discard the retired app credential saved by earlier versions of the console.
try {
  localStorage.removeItem("ts_app_token");
} catch {
  // The browser can disable access to local storage.
}

ReactDOM.createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <StaleBuildBanner />
    <SessionGate>
      <LoadOperator />
    </SessionGate>
  </React.StrictMode>,
);
