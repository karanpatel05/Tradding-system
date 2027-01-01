// What the range-edge card says besides the usual figures: the limit it shares with the
// main QQQ spread, a moved strike, and, while it is off, how real prices compare.
import { LIMIT_WARNING, NO_ROOM, movedText, pairView, priceRecordText } from "./rangeEdge.js";

export default function RangeEdgeNotes({ s, pair, priceRecord, failed = false, onEditLimit }) {
  const p = pairView(pair);
  const off = !(s?.controls?.running ?? s?.running);
  const record = off ? priceRecordText(priceRecord) : null;
  const moved = movedText(s?.session);
  if (!p && !record && !moved && !failed) return null;
  return (
    <div className="re-lines">
      {moved && <p>{moved}</p>}
      {p && <p><b>Both QQQ spreads:</b> {p.limit.charAt(0).toLowerCase() + p.limit.slice(1)}{p.follows ? ` (${p.follows.toLowerCase()})` : ""}. {p.zero ? `${p.zero} ` : ""}{p.loss}.
        {onEditLimit && <> <button type="button" className="strat-inline-link" onClick={onEditLimit}>Change the limit</button></>}</p>}
      {!p && failed && <p><b>Both QQQ spreads:</b> limit unknown right now.</p>}
      {p?.full && !off && <p className="re-warn">{NO_ROOM}</p>}
      {p?.tight && <p>{LIMIT_WARNING}</p>}
      {record && <p>{record}</p>}
    </div>
  );
}
