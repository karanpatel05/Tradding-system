// Plain-node test. Run: node frontend/src/components/charts/alerts.test.mjs
import { rearm, shouldFire, stepAlerts, stepAlertTicks } from "./alerts.js";
import { __resetSessionCalendar, applyStatus, nextSessionClose, parseTime } from "./sessionCalendar.js";

const eq = (a, b, msg) => { if (a !== b) { console.error(`FAIL: ${msg} — got ${a}, want ${b}`); process.exit(1); } };
const up = { condition: "crossing_up", value: 100 };
eq(shouldFire(up, null, 101), false, "first quote never fires a crossing");
eq(shouldFire(up, 99, 100), true, "crossing up fires at the level");
eq(shouldFire(up, 101, 102), false, "already above does not fire");
eq(shouldFire({ condition: "crossing_down", value: 100 }, 101, 99), true, "crossing down");
eq(shouldFire({ condition: "crossing", value: 100 }, 101, 99), true, "crossing either way (down)");
eq(shouldFire({ condition: "crossing", value: 100 }, 99, 101), true, "crossing either way (up)");
eq(shouldFire({ condition: "above", value: 100 }, null, 101), true, "greater than fires when already above at load");
eq(shouldFire({ condition: "above", value: 100 }, 101, 102), false, "greater than fires once per entry into the zone");
eq(shouldFire({ condition: "below", value: 100 }, 101, 99), true, "less than");
eq(shouldFire(up, 99, null), false, "missing price never fires");

// The session close comes from the server's NYSE calendar (next_session_close), never a
// client holiday list. Times are ISO with the ET offset.
eq(parseTime("2026-12-24T13:00:00-05:00"), Date.UTC(2026, 11, 24, 18), "half-day close parsed with its offset");
eq(parseTime(null), null, "null close stays unknown");
eq(parseTime("not a time"), null, "garbage is unknown");
__resetSessionCalendar();
const T = Date.UTC(2026, 11, 24, 15);
applyStatus({ next_session_close: "2026-12-24T13:00:00-05:00", next_session_open: "2026-12-28T09:30:00-05:00" }, T);
eq(nextSessionClose(T), Date.UTC(2026, 11, 24, 18), "next close from the server");
eq(nextSessionClose(Date.UTC(2026, 11, 24, 19)), null, "a passed close is not reused (unknown until the server answers)");
applyStatus({ next_session_close: null }, T);
eq(nextSessionClose(T), null, "null past the calendar horizon: unknown");
__resetSessionCalendar();
// Re-arm and creation use the server's close; unknown leaves expiry unset (fail closed).
eq(rearm({ expiry: "session" }, T, Date.UTC(2026, 11, 24, 18)).expires, Date.UTC(2026, 11, 24, 18), "rearm takes the server close");
eq(rearm({ expiry: "session" }, T, null).expires, null, "unknown close: no expiry yet");
eq(rearm({ expiry: "never" }, T, Date.UTC(2026, 11, 24, 18)).expires, null, "never stays never");
{
  const pending = { id: "p", symbol: "QQQ", condition: "above", value: 1e9, active: true, expiry: "session", expires: null };
  const filled = stepAlerts([pending], {}, { live: false, quotes: {} }, T, Date.UTC(2026, 11, 24, 18));
  eq(filled.alerts[0].expires, Date.UTC(2026, 11, 24, 18), "the engine fills a pending expiry once the close is known");
  eq(filled.changed, true, "filling counts as a change");
  eq(stepAlerts([pending], {}, { live: false, quotes: {} }, T, null).alerts[0].expires, null, "still unknown: still unset");
  eq(stepAlerts([{ ...pending, expiry: "never" }], {}, { live: false, quotes: {} }, T, 5).alerts[0].expires, null, "never is never filled");
}
// One poll at a time through stepAlerts.
const NOW = Date.UTC(2026, 10, 20, 15);
const base = { id: "a", symbol: "QQQ", condition: "crossing_up", value: 100, active: true, trigger: "once", expires: NOW + 3600e3 };
const live = p => ({ live: true, stale: false, quotes: { QQQ: { price: p } } });
let st = stepAlerts([base], {}, live(101), NOW);
eq(st.fired.length, 0, "first live quote does not fire a crossing");
eq(st.prev.QQQ, 101, "previous price recorded");
st = stepAlerts([base], { QQQ: 99 }, live(100.5), NOW);
eq(st.fired.length, 1, "once fires on the crossing");
eq(st.alerts[0].active, false, "once turns the alert off");
eq(st.alerts[0].status, "Triggered", "once status is Triggered");
const every = { ...base, trigger: "every" };
const batch = [101, 99, 101, 99].map(price => ({ symbol: "QQQ", price }));
const intraframe = stepAlertTicks([every], { QQQ: 99 }, batch, NOW);
eq(intraframe.fired.length, 2, "both crossings fire even though the frame ends where it started");
eq(intraframe.alerts[0].fires, 2, "every-time count retains intraframe crossings");
eq(stepAlertTicks([base], { QQQ: 99 }, batch, NOW).fired.length, 1, "once alert fires once across the batch");
eq(stepAlertTicks([every], { QQQ: 99 }, [{ ...batch[0], updatesPrice: false }], NOW).fired.length, 0,
  "volume-only print cannot fire an alert");
st = stepAlerts([every], { QQQ: 99 }, live(101), NOW);
eq(st.alerts[0].active, true, "every time stays on");
eq(st.alerts[0].fires, 1, "every time counts fires");
st = stepAlerts([base], { QQQ: 99 }, { live: false, stale: false, quotes: { QQQ: { price: 105 } } }, NOW + 7200e3);
eq(st.alerts[0].active, false, "expiry turns the alert off even with no live feed");
eq(st.alerts[0].status, "Expired", "expired status");
st = stepAlerts([base], { QQQ: 99 }, { live: true, stale: true, quotes: { QQQ: { price: 105 } } }, NOW);
eq(st.fired.length, 0, "stale quotes never fire");
eq(Object.keys(st.prev).length, 0, "stale feed clears previous prices");
st = stepAlerts([base], st.prev, live(105), NOW);
eq(st.fired.length, 0, "recovering feed does not fire a crossing from an old price");
eq(stepAlerts([{ ...base, active: false }], { QQQ: 99 }, live(101), NOW).changed, false, "inactive alerts are left alone");
eq(rearm({ ...base, active: false, expiry: "session", expires: NOW - 1 }, NOW, Date.UTC(2026, 10, 20, 21)).expires, Date.UTC(2026, 10, 20, 21), "re-arm gives the server's next session close");
eq(rearm({ ...base, active: false, expiry: "never", expires: null }, NOW).expires, null, "re-arm keeps never-expiring alerts open");

console.log("alerts: all tests passed");
