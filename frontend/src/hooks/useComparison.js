import { useCallback, useEffect, useState } from "react";
import { api } from "../api.js";

// The published backtests, one request for the whole Strategies page: {data, error, retry}.
export function useComparison() {
  const cache = api.comparisonCache;
  const [state, setState] = useState(() => ({ data: cache.peek(), error: null }));
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let alive = true;
    cache.load({ force: attempt > 0 }).then(
      (data) => alive && setState({ data, error: null }),
      (e) => alive && setState((s) => ({ ...s, error: e.message || "Request failed" })),
    );
    return () => { alive = false; };
  }, [cache, attempt]);
  return { ...state, retry: useCallback(() => { setState((s) => ({ ...s, error: null })); setAttempt((n) => n + 1); }, []) };
}
