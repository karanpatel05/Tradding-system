// The one status indicator in the sidebar: green when every health signal is fine,
// amber otherwise. It opens Overview's System health (the detail) on click.
import { useSystemHealth } from "../hooks/useSystemHealth.js";

const TEXT = { ok: "All systems OK", idle: "Checking systems…", warn: "Check system health", bad: "System problem" };
const DOT = { ok: "live", idle: "", warn: "warn", bad: "bad" };

export default function SystemDot({ feedConnected, onOpen }) {
  const { tone } = useSystemHealth(feedConnected);
  return (
    <button className="feed-state system-dot" onClick={onOpen} title="Open system health on Overview">
      <span className={`dot ${DOT[tone]}`} aria-hidden="true" />
      <span className="small muted">{TEXT[tone]}</span>
    </button>
  );
}
