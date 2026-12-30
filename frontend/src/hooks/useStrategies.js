import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { createCachedResource, legsVersion } from "../components/strategyCache.js";

// The strategies summary through the shared session cache. Cached data shows
// immediately; `updating` is true while a refresh runs behind it.
export function useStrategies({ refreshMs = 0 } = {}) {
  const cache = api.strategiesCache;
  const [state, setState] = useState(() => ({ data: cache.peek(), error: null, updating: false, behind: false }));
  const alive = useRef(true);

  const refresh = useCallback(
    (opts = {}) => {
      if (opts.force || !cache.isFresh()) setState((s) => ({ ...s, updating: true }));
      return cache.load(opts).then(
        (data) => {
          if (alive.current) setState({ data, error: null, updating: false, behind: false });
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
      if (alive.current) setState((s) => ({ ...s, data, error: null, behind: false }));
    });
    // The last read failed, also one another part of the page asked for: the data may be old.
    const offFailed = cache.subscribeFailed(() => {
      if (alive.current) setState((s) => ({ ...s, behind: true }));
    });
    if (!cache.isFresh()) refresh().catch(() => {});
    const timer = refreshMs ? setInterval(() => refresh().catch(() => {}), refreshMs) : null;
    return () => {
      alive.current = false;
      off();
      offFailed();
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

// Per-strategy GETs (track record, risk) through one short-lived cache per strategy,
// shared by every screen. Returns { [key]: value | null } (null: not loaded or
// unavailable). `reloadKey` forces a fresh load when it changes; `refreshMs` re-reads
// on an interval (still through the cache, so a fresh value is reused).
function keyedCache(fetchOne) {
  const caches = new Map();
  return (key) => {
    if (!caches.has(key)) caches.set(key, createCachedResource(() => fetchOne(key)));
    return caches.get(key);
  };
}

function useKeyed(cacheFor, keys, reloadKey = 0, refreshMs = 0) {
  const joined = keys.join(",");
  const [values, setValues] = useState(() =>
    Object.fromEntries(keys.map((k) => [k, cacheFor(k).peek()])));
  const lastReload = useRef(reloadKey);
  useEffect(() => {
    let alive = true;
    const list = joined ? joined.split(",") : [];
    const loadAll = (force) => {
      for (const k of list) {
        const cache = cacheFor(k);
        if (cache.peek()) setValues((r) => (r[k] === cache.peek() ? r : { ...r, [k]: cache.peek() }));
        cache
          .load({ force })
          .then((v) => alive && setValues((r) => ({ ...r, [k]: v })))
          .catch(() => alive && setValues((r) => ({ ...r, [k]: r[k] ?? null })));
      }
    };
    // Only an explicit reload bypasses the cache; new keys still reuse fresh values.
    loadAll(lastReload.current !== reloadKey);
    lastReload.current = reloadKey;
    const timer = refreshMs ? setInterval(() => loadAll(false), refreshMs) : null;
    return () => {
      alive = false;
      if (timer) clearInterval(timer);
    };
  }, [cacheFor, joined, reloadKey, refreshMs]);
  return values;
}

// Track records (/api/strategies/{key}/record), shared by Overview and Strategies.
const recordCache = keyedCache((key) => api.strategyRecord(key));
export function useStrategyRecords(keys, reloadKey = 0) {
  return useKeyed(recordCache, keys, reloadKey);
}

// Each strategy's own risk figures (/api/strategies/{key}/risk), re-read every 30 s.
const riskCache = keyedCache((key) => api.risk(key));
export function useStrategyRisk(keys, reloadKey = 0) {
  return useKeyed(riskCache, keys, reloadKey, 30000);
}
