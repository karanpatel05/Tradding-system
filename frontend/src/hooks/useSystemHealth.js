// System health for the Overview card and the sidebar's one status dot: broker, market
// data, order routing, today's fund snapshot, notices. One shared poll (cached resources),
// however many components read it.
import { useEffect, useState } from "react";
import { api } from "../api.js";
import { createCachedResource } from "../components/strategyCache.js";
import { healthRows, overallTone } from "../components/overviewData.js";
import { useAccountMode, useSystemStatus } from "./useAccountMode.js";
import { useStrategies } from "./useStrategies.js";

const alpacaCache = createCachedResource(() => api.alpacaStatus(), { freshMs: 9000 });
const ttCache = createCachedResource(() => api.ttStatus(), { freshMs: 9000 });
const etTime = (iso) =>
  new Date(iso).toLocaleTimeString("en-US", { timeZone: "America/New_York", hour: "2-digit", minute: "2-digit", hour12: false });
const usd = (n) => Number(n).toLocaleString("en-US", { style: "currency", currency: "USD" });
const snapshotCache = createCachedResource(
  () => api.allocation().then((d) => (d?.today ? `${etTime(d.today.taken_at)} ET · ${usd(d.today.equity)}` : null)),
  { freshMs: 55000 },
);

function useCached(cache, refreshMs) {
  const [value, setValue] = useState(() => cache.peek() ?? undefined);
  useEffect(() => {
    let alive = true;
    const load = () => cache.load().then((v) => alive && setValue(v), () => alive && setValue(null));
    load();
    const off = cache.subscribe((v) => alive && setValue(v));
    const id = setInterval(load, refreshMs);
    return () => {
      alive = false;
      off();
      clearInterval(id);
    };
  }, [cache, refreshMs]);
  return value;
}

export function useSystemHealth(feedConnected) {
  const mode = useAccountMode();
  const status = useSystemStatus();
  const alpaca = useCached(alpacaCache, 10000);
  const tastytrade = useCached(ttCache, 10000);
  const snapshot = useCached(snapshotCache, 60000);
  const directory = useStrategies({ refreshMs: 30000 });
  const rows = healthRows({
    mode, status, feedConnected, snapshot,
    alpaca: alpaca ?? null,
    tastytrade: tastytrade ?? null,
    notices: directory.data?.notices,
  });
  return { rows, tone: overallTone(rows) };
}
