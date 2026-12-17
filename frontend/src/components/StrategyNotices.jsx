// App-wide strategy notices from /api/strategies (`notices`), on every screen while the
// list is non-empty: warnings in red (e.g. QQQ shares left open after a pin day, ADR-0022,
// with the XSP buying-power note in its text), anything else as a plain banner. Read from
// the shared strategies cache, so it costs no extra request; it clears itself when empty.
import { useStrategies } from "../hooks/useStrategies.js";
import { strategyNotices } from "./strategyData.js";
import "./strategies.css";

export default function StrategyNotices() {
  const directory = useStrategies({ refreshMs: 60000 });
  const notices = strategyNotices(directory.data);
  if (!notices.length) return null;
  return (
    <div className="strategy-notices">
      {notices.map((n) => (
        <p key={n.key} className={"banner " + (n.level === "warn" ? "error" : "info")} role={n.level === "warn" ? "alert" : "status"}>
          {n.text}
        </p>
      ))}
    </div>
  );
}
