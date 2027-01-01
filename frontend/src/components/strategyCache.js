// Short-lived session cache for one slow GET (the /api/strategies summary).
// Overview and Strategies share it, so switching tabs or coming back from a
// strategy reuses the last answer instead of waiting on the server again.
//
// - fresh (≤ freshMs, not invalidated): reused as is, no request.
// - older but ≤ ttlMs, or invalidated: shown immediately while a refresh runs.
// - older than ttlMs: dropped, so screens never show minutes-old figures.
// Concurrent loads share one request; a response that started before an
// invalidate() (any write) or before a newer request is not stored.

export const FRESH_MS = 15_000;
export const TTL_MS = 60_000;

export function createCachedResource(fetcher, { freshMs = FRESH_MS, ttlMs = TTL_MS, now = () => Date.now() } = {}) {
  let entry = null; // { data, at, stale }
  let inflight = null; // { promise, version }
  let version = 0; // bumps on invalidate()
  let issued = 0; // request sequence
  let storedSeq = 0; // sequence of the request that produced `entry`
  const listeners = new Set();
  const failed = new Set();

  const age = () => (entry ? now() - entry.at : Infinity);
  const peek = () => (entry && age() <= ttlMs ? entry.data : null);
  const isFresh = () => !!entry && !entry.stale && age() <= freshMs;

  function load({ force = false } = {}) {
    if (!force && isFresh()) return Promise.resolve(entry.data);
    if (!force && inflight && inflight.version === version) return inflight.promise;
    const v = version;
    const seq = ++issued;
    const promise = Promise.resolve()
      .then(fetcher)
      .then((data) => {
        if (v === version && seq > storedSeq) {
          storedSeq = seq;
          entry = { data, at: now(), stale: false };
          listeners.forEach((fn) => fn(data));
        }
        return data;
      })
      .catch((e) => {
        if (seq > storedSeq) failed.forEach((fn) => fn(e));
        throw e;
      })
      .finally(() => {
        if (inflight?.promise === promise) inflight = null;
      });
    inflight = { promise, version: v };
    return promise;
  }

  return {
    peek,
    isFresh,
    load,
    // Marks the cached answer stale (still shown, refreshed on next load).
    invalidate() {
      version += 1;
      if (entry) entry.stale = true;
    },
    clear() {
      version += 1;
      entry = null;
    },
    subscribe(fn) {
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
    // Told about every read that failed with no newer answer, whoever asked for it.
    subscribeFailed(fn) {
      failed.add(fn);
      return () => failed.delete(fn);
    },
  };
}

// Position legs as a refetch trigger. The symbols are undefined until the live
// snapshot first arrives, and a dropped poll can blank them again; neither is a
// change of legs. Only a switch from one known set to another bumps `version`.
export function legsVersion(state, symbols) {
  if (symbols === undefined || symbols === state.last) return state;
  if (state.last === undefined) return { last: symbols, version: state.version };
  return { last: symbols, version: state.version + 1 };
}
