import { useEffect, useState } from "react";
import { api } from "../api.js";
import { accountModeOf } from "../components/accountMode.js";
import { createCachedResource } from "../components/strategyCache.js";

// GET /api/system/status ({mode, broker, live_keys_set?, trader, trader_reason?}) through
// one short-lived cache shared by every component that needs the account mode (badge,
// labels, confirmations), re-read every 30 s. FAIL SAFE: until the first answer the mode
// is "unknown" (confirmations on); after an answer, a later failed read keeps the last
// known status rather than dropping back to unknown.
const statusCache = createCachedResource(() => api.systemStatus());
let lastKnown = null;

export function useSystemStatus(refreshMs = 30000) {
  const [health, setHealth] = useState(() => statusCache.peek() ?? lastKnown);
  useEffect(() => {
    let alive = true;
    const load = () =>
      statusCache.load().then((h) => {
        lastKnown = h;
        if (alive) setHealth(h);
      }, () => {});
    load();
    const off = statusCache.subscribe((h) => {
      lastKnown = h;
      if (alive) setHealth(h);
    });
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
