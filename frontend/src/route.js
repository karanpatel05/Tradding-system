// The app's two addresses: "/" is the landing page and "/dashboard" the dashboard, which
// asks for the password when it's needed. The server sends the same index.html for both.
export const HOME = "/";
export const DASHBOARD = "/dashboard";

// Which page an address opens. Links from before the split ("/?strategy=…") still work:
// they are sent on to the dashboard. Any other path was the dashboard too, and still is.
export function routeFor({ pathname, search = "", hash = "" }) {
  if (pathname !== HOME && pathname !== "/index.html") return { page: "dashboard" };
  const old = new URLSearchParams(search);
  if (old.has("strategy") || old.has("backtest")) return { page: "dashboard", moveTo: DASHBOARD + search + hash };
  return { page: "landing" };
}
