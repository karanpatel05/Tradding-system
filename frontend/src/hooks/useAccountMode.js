import { useEffect, useState } from "react";
import { api } from "../api.js";
import { accountModeOf } from "../components/accountMode.js";
import { createCachedResource } from "../components/strategyCache.js";

// GET /api/system/status ({mode, broker, live_keys_set?, trader, trader_reason?}) through
// one short-lived cache shared by every component that needs the account mode (badge,
// labels, confirmations), re-read every 30 s. Paper until the first answer, and on a
// server without the route.
const statusCache = createCachedResource(() => api.systemStatus());

export function useSystemStatus(refreshMs = 30000) {
  const [health, setHealth] = useState(() => statusCache.peek());
  useEffect(() => {
    let alive = true;
    const load = () =>
      statusCache.load().then((h) => alive && setHealth(h), () => {});
    load();
    const off = statusCache.subscribe((h) => alive && setHealth(h));
    const id = setInterval(load, refreshMs);
    return () => {
      alive = false;
      off();
      clearInterval(id);
    };
  }, [refreshMs]);
  return health;
}

export function useAccountMode() {
  return accountModeOf(useSystemStatus());
}
