// The app's front page: the same page as the public copy (Landing PAGE/), from the same files. It
// loads before login, so it holds nothing from the account and asks the server only one
// thing: whether this browser is already logged in. If that fails, the page is unchanged.
import page from "../../Landing PAGE/src/index.html?raw";
import "../../Landing PAGE/src/style.css";
import { appPage } from "../../Landing PAGE/content.mjs";
import { API_BASE } from "./apiBase.js";
import { DASHBOARD } from "./route.js";
import { needsLogin, sessionStateOf } from "./session.js";

export const landingHtml = () => appPage(page, DASHBOARD);

// "Open dashboard" when no password would be asked for, else "Log in".
export async function buttonText(ask) {
  try {
    const res = await ask();
    if (!res.ok) return "Log in";
    const data = await res.json();
    return typeof data?.required === "boolean" && !needsLogin(sessionStateOf(data)) ? "Open dashboard" : "Log in";
  } catch {
    return "Log in";
  }
}

export function showLanding(root) {
  root.innerHTML = landingHtml(); // our own file, built in; nothing from the server or the address
  const button = document.getElementById("login");
  const update = async () => {
    button.textContent = await buttonText(() => fetch(`${API_BASE}/api/session`, { credentials: "include", cache: "no-store" }));
  };
  update();
  // Back from the dashboard: the browser may show this page as it was, before the login.
  window.addEventListener("pageshow", (e) => e.persisted && update());
  // The page wasn't there yet when the browser looked for "#stack".
  if (window.location.hash.length > 1) document.getElementById(window.location.hash.slice(1))?.scrollIntoView();
}
