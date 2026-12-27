// Beside Emergency stop's confirm: it closes both QQQ spreads. Drawn inside its own error
// boundary and never waited for, so it can't hold up or break Emergency stop.
import { useStrategies } from "../hooks/useStrategies.js";
import { STOP_NOTE, stopClosesBoth } from "./rangeEdge.js";

export default function QqqStopNote() {
  const directory = useStrategies();
  return stopClosesBoth(directory.data, directory.error) ? <span className="kill-note">{STOP_NOTE}</span> : null;
}
