// The dashboard's page: the session check, then the login screen or the dashboard.
import React from "react";
import ReactDOM from "react-dom/client";
import "./fonts/fonts.css";
import Contain from "./components/Contain.jsx";
import LoadOperator from "./components/LoadOperator.jsx";
import SessionGate from "./components/SessionGate.jsx";
import StaleBuildBanner from "./components/StaleBuildBanner.jsx";

// Discard the retired app credential saved by earlier versions of the console.
try {
  localStorage.removeItem("ts_app_token");
} catch {
  // The browser can disable access to local storage.
}

// Back or Forward can bring this page back exactly as it was left, account figures and all,
// after a logout. Load it again instead, so the session is checked first.
window.addEventListener("pageshow", (e) => {
  if (e.persisted) window.location.reload();
});

ReactDOM.createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <Contain name="The new-version bar"><StaleBuildBanner /></Contain>
    <SessionGate>
      <LoadOperator />
    </SessionGate>
  </React.StrictMode>,
);
