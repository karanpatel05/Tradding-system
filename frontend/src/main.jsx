// The app's one page, at "/" and at "/dashboard" (the server sends the same index.html for
// both): the session check, then the login screen or the dashboard.
import React from "react";
import ReactDOM from "react-dom/client";
import "./fonts/fonts.css";
import Contain from "./components/Contain.jsx";
import LoadOperator from "./components/LoadOperator.jsx";
import SessionGate from "./components/SessionGate.jsx";
import StaleBuildBanner from "./components/StaleBuildBanner.jsx";
import { guardRestoredPage } from "./restoredPage.js";

// Discard the retired app credential saved by earlier versions of the console.
try {
  localStorage.removeItem("ts_app_token");
} catch {
  // The browser can disable access to local storage.
}

guardRestoredPage();

ReactDOM.createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <Contain name="The new-version bar"><StaleBuildBanner /></Contain>
    <SessionGate>
      <LoadOperator />
    </SessionGate>
  </React.StrictMode>,
);
