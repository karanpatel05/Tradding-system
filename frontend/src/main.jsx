import React from "react";
import ReactDOM from "react-dom/client";
import "./styles.css";
import App from "./App.jsx";
import SessionGate from "./components/SessionGate.jsx";
import StaleBuildBanner from "./components/StaleBuildBanner.jsx";
import "./operator.css";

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
      <App />
    </SessionGate>
  </React.StrictMode>,
);
