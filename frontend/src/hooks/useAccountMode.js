import { useEffect, useState } from "react";
import { api } from "../api.js";
import { accountModeOf } from "../components/accountMode.js";
import { createCachedResource } from "../components/strategyCache.js";

// /health through one short-lived cache shared by every component that needs the account
// mode (badge, labels, confirmations), re-read every 30 s. Paper until the first answer.
const healthCache = createCachedResource(() => api.health());

export function useHealth(refreshMs = 30000) {
  const [health, setHealth] = useState(() => healthCache.peek());
  useEffect(() => {
    let alive = true;
    const load = () =>
      healthCache.load().then((h) => alive && setHealth(h), () => {});
    load();
    const off = healthCache.subscribe((h) => alive && setHealth(h));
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
  return accountModeOf(useHealth());
}
