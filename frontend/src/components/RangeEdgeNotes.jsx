// What the range-edge card says besides the usual figures: the limit it shares with the
// main QQQ spread, a moved strike, and, while it is off, how real prices compare.
import { useEffect, useState } from "react";
import { api } from "../api.js";
import { movedText, pairView, priceRecordText } from "./rangeEdge.js";

export function RangeEdgeLines({ s, pair, priceRecord, failed = false }) {
  const p = pairView(pair);
  const off = !(s?.controls?.running ?? s?.running);
  const record = off ? priceRecordText(priceRecord) : null;
  const moved = movedText(s?.session);
  if (!p && !record && !moved && !failed) return null;
  return (
    <div className="re-lines">
      {moved && <p>{moved}</p>}
      {p && <p><b>Both QQQ spreads:</b> {p.limit.charAt(0).toLowerCase() + p.limit.slice(1)}{p.follows ? ` (${p.follows.toLowerCase()})` : ""}. {p.loss}.</p>}
      {!p && failed && <p><b>Both QQQ spreads:</b> limit unknown right now.</p>}
      {p?.noRoom && <p className="re-warn">{p.noRoom}</p>}
      {record && <p>{record}</p>}
    </div>
  );
}

export default function RangeEdgeNotes({ s, reload = 0 }) {
  const [state, setState] = useState({ pair: null, priceRecord: null, failed: false });
  useEffect(() => {
    let alive = true;
    const load = () => Promise.allSettled([api.cap(s.key), api.strategy(s.key)]).then(([cap, detail]) => {
      if (!alive) return;
      setState({ pair: cap.value?.pair ?? null, priceRecord: detail.value?.price_record ?? null,
        failed: cap.status === "rejected" && cap.reason?.status !== 404 });
    });
    load();
    const id = setInterval(load, 60000);
    return () => { alive = false; clearInterval(id); };
  }, [s.key, reload]);
  return <RangeEdgeLines s={s} {...state} />;
}
