// The app's own strategies, for when the list can't be read: Pause only needs the key. It isn't
// known then whether they are on; pausing one that is off leaves it off.
const NAMES = { qqq_credit_spread: "QQQ First-Hour Credit Spread", qqq_range_edge: "QQQ range-edge spread $1", xsp_iron_fly: "XSP 0DTE Iron Fly" };
export const UNREAD = Object.entries(NAMES).map(([key, name]) => ({ key, name, ready: true, status: null,
  controls: { state: "unknown", label: "Not known if it is on", running: true, can_pause: true, can_start: false } }));

// Which strategies the "Running now" row at the top of Strategies shows. Pause is the first
// step out of a trade, so a strategy stays in it until its pause is answered and read.
import { isPausing } from "../strategySwitch.js";
import { isOn } from "../pauseAll.js";
import { withUnsavedPause } from "../pauseNotice.js";

// [{row, s, on, managing}]: `row` as the server lists it, `s` with an unsaved pause counted
// as still on. A strategy that runs outside the app has no switch here.
export function pauseRow(strategies, notices = {}, waiting = {}) {
  return (strategies || []).filter((s) => s.ready && !s.archived && !s.external_runner).map((row) => {
    const seen = withUnsavedPause(row, notices);
    const managing = isPausing(seen), on = !managing && isOn(seen);
    // Saved as on without running here: it starts again with the server, so Pause is offered.
    const s = on && !(seen.controls?.running ?? seen.running)
      ? { ...seen, controls: { ...seen.controls, state: "waiting", label: "Saved as on, not running now", running: true, can_pause: true, can_start: false } } : seen;
    return { row, s, on, managing };
  }).filter((x) => x.on || x.managing || waiting[x.row.key] || (notices[x.row.key] && !notices[x.row.key].closed));
}
