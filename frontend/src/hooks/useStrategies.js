import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { createCachedResource, legsVersion } from "../components/strategyCache.js";

// The strategies summary through the shared session cache. Cached data shows
// immediately; `updating` is true while a refresh runs behind it.
export function useStrategies({ refreshMs = 0 } = {}) {
  const cache = api.strategiesCache;
  const [state, setState] = useState(() => ({ data: cache.peek(), error: null, updating: false }));
  const alive = useRef(true);

  const refresh = useCallback(
    (opts = {}) => {
      if (opts.force || !cache.isFresh()) setState((s) => ({ ...s, updating: true }));
      return cache.load(opts).then(
        (data) => {
          if (alive.current) setState({ data, error: null, updating: false });
          return data;
        },
        (e) => {
          if (alive.current) setState((s) => ({ ...s, error: e.message, updating: false }));
          throw e;
        },
      );
    },
    [cache],
  );

  useEffect(() => {
    alive.current = true;
    const off = cache.subscribe((data) => {
      if (alive.current) setState((s) => ({ ...s, data, error: null }));
    });
    if (!cache.isFresh()) refresh().catch(() => {});
    const timer = refreshMs ? setInterval(() => refresh().catch(() => {}), refreshMs) : null;
    return () => {
      alive.current = false;
      off();
      if (timer) clearInterval(timer);
    };
  }, [cache, refresh, refreshMs]);

  return { ...state, refresh };
}

// A counter that changes only when the position legs really change (see legsVersion).
export function useLegsVersion(symbols) {
  const ref = useRef({ last: undefined, version: 0 });
  ref.current = legsVersion(ref.current, symbols);
  return ref.current.version;
}

// Track records (/api/strategies/{key}/record), one short-lived cache per strategy,
// shared by Overview and Strategies. Returns { [key]: record | null } (null: not loaded
// or unavailable); `reloadKey` forces a fresh load when it changes.
const recordCaches = new Map();
const recordCache = (key) => {
  if (!recordCaches.has(key)) recordCaches.set(key, createCachedResource(() => api.strategyRecord(key)));
  return recordCaches.get(key);
};

export function useStrategyRecords(keys, reloadKey = 0) {
  const joined = keys.join(",");
  const [records, setRecords] = useState(() =>
    Object.fromEntries(keys.map((k) => [k, recordCache(k).peek()])));
  const lastReload = useRef(reloadKey);
  useEffect(() => {
    let alive = true;
    // Only an explicit reload bypasses the cache; new keys still reuse fresh records.
    const force = lastReload.current !== reloadKey;
    lastReload.current = reloadKey;
    for (const k of joined ? joined.split(",") : []) {
      const cache = recordCache(k);
      if (cache.peek()) setRecords((r) => (r[k] === cache.peek() ? r : { ...r, [k]: cache.peek() }));
      cache
        .load({ force })
        .then((rec) => alive && setRecords((r) => ({ ...r, [k]: rec })))
        .catch(() => alive && setRecords((r) => ({ ...r, [k]: r[k] ?? null })));
    }
    return () => {
      alive = false;
    };
  }, [joined, reloadKey]);
  return records;
}
