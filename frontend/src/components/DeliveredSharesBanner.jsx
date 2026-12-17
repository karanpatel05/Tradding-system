// App-wide red banner while QQQ shares are open after a pin day (ADR-0022): assignment
// or exercise delivered shares that the strategy did not intend to hold. It shows on
// every screen, every day, until the account is flat in them, and notes the possible
// effect on XSP's buying power. Read from the shared strategies cache (no extra request).
import { useStrategies } from "../hooks/useStrategies.js";
import { deliveredShares, sessionDayLabel } from "./strategyData.js";
import "./strategies.css";

const count = (n) => Math.abs(n).toLocaleString("en-US");

export default function DeliveredSharesBanner() {
  const directory = useStrategies({ refreshMs: 60000 });
  const open = deliveredShares(directory.data);
  if (!open) return null;
  return (
    <div className="banner error shares-banner" role="alert">
      {open.rows.map((r, i) => (
        <p key={`${r.symbol}-${r.sessionDate || i}`}>
          <b>{r.symbol} shares open: {r.side} {count(r.quantity)}</b>
          {r.since ? ` since ${sessionDayLabel(r.since) || r.since}` : ""}
          {r.sessionDate && r.sessionDate !== r.since ? ` (pin day ${sessionDayLabel(r.sessionDate) || r.sessionDate})` : ""}
          {r.message ? `. ${r.message}` : ". Close them at the broker."}
        </p>
      ))}
      {open.note && <p className="shares-banner-note">{open.note}</p>}
    </div>
  );
}
