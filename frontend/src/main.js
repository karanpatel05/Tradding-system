// Opens the page this address is for. Each page downloads only its own code: the landing
// page has nothing of the login or the dashboard, and the dashboard comes after the login.
import { routeFor } from "./route.js";

const { page, moveTo } = routeFor(window.location);
if (moveTo) window.history.replaceState(null, "", moveTo);

const opening = page === "landing"
  ? import("./landing.js").then((m) => m.showLanding(document.getElementById("root")))
  : import("./console.jsx");

// Usually a page opened just before an update: its files are gone from the server.
opening.catch((error) => {
  console.error(error);
  const button = Object.assign(document.createElement("button"), { textContent: "Reload" });
  button.addEventListener("click", () => window.location.reload());
  const text = Object.assign(document.createElement("p"), { textContent: "This page didn't load. The app may have just been updated or restarted." });
  const box = document.createElement("div");
  box.setAttribute("role", "alert");
  box.style.cssText = "padding: 40px 24px; color: #fafafa; font: 16px/1.5 -apple-system, sans-serif";
  box.append(text, button);
  document.getElementById("root").replaceChildren(box);
});
