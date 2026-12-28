// What the range-edge screens need besides the strategy's own row: the limit it shares with
// the main QQQ spread and its record of real prices. Any other key asks for nothing.
import { useEffect, useState } from "react";
import { api } from "../api.js";
import { RANGE_EDGE_KEY } from "../components/rangeEdge.js";

const EMPTY = { pair: null, priceRecord: null, failed: false };

export function useRangeEdge(key, reload = 0) {
  const [state, setState] = useState(EMPTY);
  const wanted = key === RANGE_EDGE_KEY;
  useEffect(() => {
    if (!wanted) return undefined;
    let alive = true;
    const load = () => Promise.allSettled([api.cap(RANGE_EDGE_KEY), api.strategy(RANGE_EDGE_KEY)]).then(([cap, detail]) => {
      if (!alive) return;
      // 404: a server where it has no cap yet, so there is nothing to say.
      setState({ pair: cap.value?.pair ?? null, priceRecord: detail.value?.price_record ?? null,
        failed: cap.status === "rejected" && cap.reason?.status !== 404 });
    });
    load();
    const id = setInterval(load, 60000);
    return () => { alive = false; clearInterval(id); };
  }, [wanted, reload]);
  return wanted ? state : EMPTY;
}
