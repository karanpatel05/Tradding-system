// Plain-node test (no runner configured). Run: node frontend/src/components/charts/chartMath.test.mjs
import { logPriceTicks, onTimeTick, timeTickMinutes, labelGaps, timeTickStride, defaultViewLength, priceTicks, resizeViewLength, aggregate, applyTradeTicks, axisFontSize, bollinger, chartWindow, viewWindow, wheelBars, crossovers, donchian, ema, heikinAshi, makeScale, normalizeBars, reconcileHistory, rsi, sessionOf, sessionStats, sma, sourceValues, zoomChartView } from "./chartMath.js";
import { applyStudy, studyValues } from "./chartData.js";

const eq = (a, b, msg) => {
  const ok = typeof b === "number" ? Math.abs(a - b) < 1e-6 : a === b;
  if (!ok) { console.error(`FAIL: ${msg} — got ${a}, want ${b}`); process.exit(1); }
};

// 14:30 UTC on 20 Nov 2026 is 09:30 in New York; 03:00 UTC is still the 19th there.
eq(sessionOf(Date.UTC(2026, 10, 20, 14, 30)), "2026-11-20", "session is the New York date");
eq(sessionOf(Date.UTC(2026, 10, 20, 3, 0)), "2026-11-19", "late UTC night belongs to prior ET day");

const raw = [0, 1, 2, 3, 4].map(i => ({
  time: Date.UTC(2026, 10, 20, 14, 30 + i * 15), open: 100 + i, high: 102 + i, low: 99 + i,
  close: 101 + i, volume: 10,
}));
const bars = normalizeBars(raw);
eq(bars[0].session, "2026-11-20", "normalized bar has session");
eq(bars[0].value, (102 + 99 + 101) / 3 * 10, "value is typical price times volume");

const hourly = aggregate(bars, 4);
eq(hourly.length, 2, "five 15m bars make one full hour and one partial");
eq(hourly[0].open, 100, "aggregate keeps first open");
eq(hourly[0].close, 104, "aggregate keeps last close");
eq(hourly[0].high, 105, "aggregate takes max high");
eq(hourly[0].low, 99, "aggregate takes min low");
eq(hourly[0].volume, 40, "aggregate sums volume");
eq(bars[0].close, 101, "aggregate does not mutate input");

const nextDay = normalizeBars([{ ...raw[0], time: Date.UTC(2026, 10, 23, 14, 30) }]);
eq(aggregate([...bars.slice(0, 2), ...nextDay], 4).length, 2, "aggregate never merges across sessions");

// All ticks in a display frame contribute to OHLCV even when the price returns
// to its starting level, including fractional shares and a delayed print.
const start = raw[0].time;
const sale = (seconds, price, size = 1) => ({ time: start + seconds * 1000, price, size });
const live = applyTradeTicks([], [sale(15, 101), sale(35, 103, 0.5), sale(35, 102),
  sale(60, 104, 3), sale(5, 100), sale(50, 101)], "1m");
eq(live.length, 2, "a new minute rolls over");
eq(live[0].open, 100, "earliest observed trade opens the candle");
eq(live[0].close, 101, "last trade in first minute closes that minute");
eq(live[0].high, 103, "intrabracket high is retained");
eq(live[0].low, 100, "intrabracket low is retained");
eq(live[0].volume, 4.5, "every trade contributes its size once");
eq(live[0].value, 455.5, "live VWAP numerator uses traded value");
eq(live[1].close, 104, "late trade does not rewind latest price");
const ticked = applyTradeTicks(bars.slice(0, 1), [sale(10, 110, 2)], "1m");
eq(ticked[0].open, 100, "history retains open");
eq(ticked[0].close, 110, "live trade updates close");
eq(ticked[0].volume, 12, "live trade updates volume");
eq(bars[0].volume, 10, "cached feed bars remain immutable");
const merged = reconcileHistory(bars.slice(0, 1), [...ticked, live[1]], "1m");
eq(merged[0].close, 110, "late REST response cannot undo observed close");
eq(merged[0].volume, 12, "overlapping snapshot never double-counts live volume");
eq(merged[1].close, 104, "a response ending earlier preserves new tick-built candles");
eq(reconcileHistory(bars.slice(0, 1), ticked, "1m", false)[0].close, 101, "offline refresh can update last price");
eq(aggregate([bars[0], bars[4]], 4).length, 2, "missing intervals cannot extend an hourly bar");
eq(applyTradeTicks([], [sale(3599, 101), sale(3600, 102)], "1h")[1].time,
  start + 3600e3, "hourly trade buckets align to the market open");
const daily = applyTradeTicks([bars[0]], [sale(900, 110),
  { time: nextDay[0].time, price: 103, size: 7 }], "1D");
eq(daily.length, 2, "daily merges existing history by NY date before rolling");
eq(daily[0].close, 110, "same-session daily candle updates");
eq(daily[1].session, "2026-11-23", "new NY session opens a daily bar");
eq(daily[1].time, Date.UTC(2026, 10, 23, 14, 30), "winter daily bar starts at 09:30 EST");
eq(applyTradeTicks([], [{ time: Date.UTC(2026, 6, 1, 14), price: 103, size: 2 }], "1D")[0].time,
  Date.UTC(2026, 6, 1, 13, 30), "summer daily bar starts at 09:30 EDT");
const rawDaily = normalizeBars([{ ...raw[0], time: Date.UTC(2026, 10, 20) }], "1d");
eq(rawDaily[0].session, "2026-11-20", "DXLink midnight UTC stamp means the US trading date");
eq(applyTradeTicks(rawDaily, [sale(50, 105)], "1D").length, 1, "same-day trade updates the daily history candle");
const pending = new Map();
const oddLot = { ...sale(1, 500, 0.25), updatesPrice: false };
const waiting = applyTradeTicks([], [oddLot], "1m", pending);
eq(waiting.length, 0, "volume-only trade cannot set a candle price");
const oddLots = applyTradeTicks(waiting, [sale(2, 100), { ...oddLot, time: start + 3000 }], "1m", pending);
eq(oddLots[0].volume, 1.5, "volume-only trades before and after the first eligible price count");
eq(oddLots[0].high, 100, "volume-only trades do not set the high");
eq(oddLots[0].close, 100, "volume-only trades do not set the close");
eq(pending.size, 0, "pending volume clears once consumed");
const earlyClose = Date.UTC(2026, 10, 27, 18); // 13:00 ET
const closing = applyTradeTicks([], [
  { time: earlyClose - 1000, price: 103, size: 2 },
  { time: earlyClose, barTime: earlyClose - 1, price: 104, size: 3 },
], "1m");
eq(closing.length, 1, "closing print lands on the final minute of an early-close session");
eq(closing[0].time, earlyClose - 60000, "no 13:00 candle follows the early close");
eq(closing[0].volume, 5, "final minute includes closing print size");
eq(closing[0].lastTradeTime, earlyClose, "closing trade keeps its exchange timestamp");
const scrollBars = Array.from({ length: 30 }, (_, time) => ({ time }));
const panned = { length: 10, endTime: 22 };
eq(chartWindow(scrollBars, { length: 10, endTime: null }).end, 30, "latest view follows appended bars");
eq(chartWindow(scrollBars.slice(0,-1), panned).start, 13, "panned view starts at chosen time");
eq(chartWindow(scrollBars, panned).start, 13, "new candle does not move a panned view");
eq(chartWindow([{time:-1}, ...scrollBars], panned).end, 24, "backfill preserves the visible time anchor");

const initialView = { length: 80, offset: 0, scale: 1 };
const closer = zoomChartView(200, initialView, 0.8, 0.25);
eq(closer.length, 64, "zoom in enlarges candle spacing");
eq(closer.scale, 0.8, "zoom in magnifies the price scale too");
eq(closer.offset, 12, "the time under the pointer stays in place");
const restored = zoomChartView(200, closer, 1.25, 0.25);
eq(restored.length, 80, "zooming back out restores candle spacing");
eq(restored.offset, 0, "zooming back out restores the original time window");
eq(restored.scale, 1, "zooming back out restores price magnification");
const nearest = zoomChartView(200, initialView, 0.01, 1);
eq(nearest.scale, 10 / 80, "price zoom uses the actual change in candle spacing at the limit");
eq(zoomChartView(200, nearest, 0.8, 1).scale, nearest.scale, "zoom at the time limit leaves the price scale steady");
eq(zoomChartView(200, { ...initialView, scale: 0.5 }, 0.8, 1).scale, 0.4, "zoom respects a manually adjusted price scale");

const e = ema([10, 20], 3);
eq(e[0], 10, "ema seeds with first value");
eq(e[1], 15, "ema k = 2/(n+1)");

eq(rsi([1, 2, 3], 14)[2], null, "rsi needs more than period values");
const rising = Array.from({ length: 20 }, (_, i) => i);
eq(rsi(rising, 14)[14], 100, "only gains gives rsi 100");
eq(rsi(rising, 14)[13], null, "values before the period are null");
const zigzag = Array.from({ length: 30 }, (_, i) => (i % 2 ? 1 : 0));
const mid = rsi(zigzag, 14)[29];
eq(mid > 45 && mid < 55, true, "equal gains and losses gives rsi near 50");

const cross = crossovers([1, 2, 3, 2, 1], [2, 2, 2, 2, 2]);
eq(cross.length, 2, "one cross up and one cross down");
eq(cross[0].index, 2, "cross up happens when fast first exceeds slow");
eq(cross[0].direction, "up", "first cross is up");
eq(cross[1].index, 4, "cross down when fast drops below");
eq(cross[1].direction, "down", "second cross is down");

const twoDays = normalizeBars([
  { time: Date.UTC(2026, 10, 19, 20, 55), open: 99, high: 100, low: 98, close: 100, volume: 5 },
  ...raw,
]);
const stats = sessionStats(twoDays);
eq(stats.prevClose, 100, "previous close from prior session");
eq(stats.last, 105, "last close");
eq(stats.changePct, 5, "change percent from previous close");
eq(stats.open, 100, "session open");
eq(stats.high, 106, "session high");
eq(stats.low, 99, "session low");
eq(stats.volume, 50, "session volume excludes prior day");
eq(sessionStats([]), null, "no bars gives no stats");

// Live sessions can open with zero-volume bars; VWAP must stay a finite number.
const quiet = normalizeBars([{ ...raw[0], volume: 0 }, raw[1]]);
const vwap = studyValues(quiet, { type: "VWAP" });
eq(Number.isFinite(vwap[0]), true, "zero-volume first bar gives finite VWAP");
eq(vwap[0], quiet[0].close, "VWAP uses the close until volume arrives");
eq(vwap[1], quiet[1].value / quiet[1].volume, "VWAP accumulates once volume arrives");

// SMA, Bollinger, Donchian, Heikin Ashi, sources and the shared scale.
const s3 = sma([1, 2, 3, 4], 3);
eq(s3[1], null, "sma is null before the period");
eq(s3[2], 2, "sma of 1,2,3");
eq(s3[3], 3, "sma rolls forward");
const bb = bollinger([2, 4, 4, 4, 5, 5, 7, 9], 8, 2);
eq(bb.mid[7], 5, "bollinger middle is the sma");
eq(bb.upper[7], 9, "bollinger upper = mid + 2 * population sd (sd 2)");
eq(bb.lower[7], 1, "bollinger lower = mid - 2 * sd");
eq(bb.upper[6], null, "bollinger bands null before the period");
const dc = donchian(bars, 3);
eq(dc.upper[1], null, "donchian null before the period");
eq(dc.upper[2], 104, "donchian upper is the highest high");
eq(dc.lower[2], 99, "donchian lower is the lowest low");
eq(dc.mid[2], 101.5, "donchian middle");
const ha = heikinAshi(bars);
eq(ha[0].close, (100 + 102 + 99 + 101) / 4, "heikin ashi close is the OHLC average");
eq(ha[1].open, (ha[0].open + ha[0].close) / 2, "heikin ashi open is the prior HA midpoint");
eq(ha[0].high >= ha[0].open && ha[0].high >= ha[0].close, true, "heikin ashi high covers body");
eq(sourceValues(bars, "hl2")[0], 100.5, "hl2 source");
eq(sourceValues(bars, "open")[0], 100, "open source");
const lin = makeScale({ low: 100, high: 200, top: 10, height: 100 });
eq(lin.y(200), 10, "linear scale maps high to top");
eq(lin.y(150), 60, "linear scale midpoint");
eq(lin.invert(60), 150, "linear invert round-trips");
const lg = makeScale({ low: 100, high: 400, top: 0, height: 100, mode: "log" });
eq(lg.y(200), 50, "log scale puts the geometric midpoint at half height");
eq(lg.invert(lg.y(321)), 321, "log invert round-trips");
eq(makeScale({ low: 1, high: 2, top: 0, height: 1, mode: "percent", base: 100 }).label(105), "+5.00%", "percent labels from base");
eq(axisFontSize(400, 750, false), 11, "narrow panes retain compact axis labels");
eq(axisFontSize(1200, 240, true), 11, "shallow panes retain compact axis labels even in fullscreen");
const windowFont = axisFontSize(1280, 800, false);
eq(axisFontSize(1800, 1000, false) > windowFont, true, "enlarging a desktop pane grows its scale labels");
eq(axisFontSize(1280, 800, true) > windowFont, true, "fullscreen grows the scales even at unchanged dimensions");

// Apply-to-all never overwrites an unrelated EMA/SMA line.
const pane2 = [{ id: "fast", type: "EMA", period: 9 }, { id: "r", type: "RSI", period: 14 }];
const ema50 = { id: "new1", type: "EMA", period: 50, color: "#f0657a" };
const applied = applyStudy(pane2, ema50);
eq(applied.length, 3, "EMA 50 is appended when the pane has no EMA 50");
eq(applied[0].period, 9, "existing EMA 9 is untouched");
eq(applied[2].period, 50, "appended copy has the new length");
eq(applied[2].id !== "new1", true, "appended copy gets its own id");
eq(applyStudy(applied, { ...ema50, id: "other", color: "#fff" }).length, 3, "a matching EMA 50 is updated, not duplicated");
eq(applyStudy(pane2, { id: "x", type: "EMA", period: 9, color: "#abc" })[0].color, "#abc", "same type + length updates in place");
eq(applyStudy(pane2, { id: "fast", type: "EMA", period: 12 })[0].period, 12, "id match updates that study");
eq(applyStudy(pane2, { id: "zz", type: "RSI", period: 21 })[1].period, 21, "single-instance types replace their study");
eq(applyStudy(pane2, { id: "zz", type: "RSI", period: 21 })[1].id, "r", "replaced study keeps the pane's id");

console.log("chartMath: all tests passed");

// Trackpad scroll follows the fingers: candles moved = pixels / candle width, fractions carried
// between events. A Mac swipe fires dozens of small events; a fixed step per event flung the chart
// to its edges (a gentle swipe toward the right pinned it to the newest candle).
{
  let carry = 0, moved = 0;
  for (let i = 0; i < 30; i++) { const r = wheelBars(carry, 4, 0, 600, 80); carry = r.carry; moved += r.bars; }
  eq(moved, 16, "120 px of swipe at 7.5 px per candle moves 16 candles, not 210");
  let c = 0, m = 0;
  for (let i = 0; i < 3; i++) { const r = wheelBars(c, -2.5, 0, 600, 80); c = r.carry; m += r.bars; }
  eq(m, -1, "small deltas accumulate and keep their direction");
  eq(wheelBars(0, 1, 1, 600, 80).bars, 2, "line-mode deltas count as 16 px per line");
  eq(wheelBars(0, 0, 0, 600, 80).bars, 0, "no horizontal movement moves nothing");
}
console.log("wheelBars ok");

// Scrolling past the newest candle leaves blank "future" slots on the right, up to half the view,
// so the latest candle can sit in the centre. Offset counts candles back from the newest.
{
  const at = (o) => viewWindow(500, 80, o);
  eq(JSON.stringify(at(0)), JSON.stringify({ start: 420, end: 500, offset: 0, minOffset: -40 }), "offset 0: newest candle at the right edge");
  eq(JSON.stringify(at(-10)), JSON.stringify({ start: 430, end: 500, offset: -10, minOffset: -40 }), "negative offset: 10 blank slots on the right");
  eq(at(-100).offset, -40, "blank space is capped at half the view (latest candle centred)");
  eq(at(-100).start, 460, "at the cap, the last 40 candles fill the left half");
  eq(at(10_000).offset, 420, "scrolling back stops at the oldest candle");
  eq(at(10_000).start, 0, "oldest window starts at the first candle");
  eq(viewWindow(30, 30, -7).minOffset, -15, "short history: cap is still half the view");
}
console.log("viewWindow ok");
eq(chartWindow(scrollBars, { length: 10, endTime: null, futureSlots: 3 }).offset, -3,
  "future spacing stays in place while new trades arrive");

// Expanding a chart shows more of it instead of stretching the same candles: the view keeps a
// constant candle width (about 10 px), and the price axis adds round-number labels as it grows.
{
  eq(defaultViewLength(798), 80, "a normal-size chart opens with the usual 80 candles");
  eq(defaultViewLength(1560), 156, "a wide chart opens with more candles at the same width");
  eq(defaultViewLength(40), 10, "never fewer than 10 candles");
  eq(defaultViewLength(9000), 400, "never more than 400 candles");
  const wide = resizeViewLength(80, 798, 1560);
  eq(wide, 156, "expanding keeps candle width and shows more candles");
  eq(resizeViewLength(wide, 1560, 798), 80, "collapsing restores the previous candle count");
  eq(resizeViewLength(120, 800, 800), 120, "no width change keeps a zoomed view as it is");
  eq(resizeViewLength(80, 0, 800), 80, "an unknown previous width changes nothing");

  const small = priceTicks(605.6, 663.92, 380, 40);
  const big = priceTicks(605.6, 663.92, 760, 40);
  eq(big.length > small.length, true, "a taller price axis gets more labels");
  eq(small.every(p => Math.abs(p / 5 - Math.round(p / 5)) < 1e-9 || Math.abs(p / 10 - Math.round(p / 10)) < 1e-9), true, "labels sit on round prices");
  eq(small.every(p => p >= 605.6 && p <= 663.92), true, "labels stay inside the visible range");
  const gap = (big[1] - big[0]) * 760 / (663.92 - 605.6);
  eq(gap >= 40, true, "labels keep at least the minimum gap");
  eq(JSON.stringify(priceTicks(0.95, 1.05, 400, 60)), JSON.stringify([0.96, 0.98, 1, 1.02, 1.04]), "sub-dollar ranges get fine round steps");
  eq(priceTicks(100, 100, 400, 40).length, 0, "a flat range has nothing to label");
}
console.log("axis density ok");

// By default each axis shows as many labels as fit: spacing comes from the label's own size
// (font height for prices, text width for times) plus a little padding, not a fixed 30/64 px.
{
  const g = labelGaps(12);
  eq(g.price, 18, "price labels need about 1.5x their font height");
  eq(g.time(5), 44, "a 5-character time label needs its width plus padding");
  eq(labelGaps(16).price > g.price, true, "bigger labels need more room");
  eq(timeTickStride(6, 44), 8, "6 px candles: a time label every 8 candles");
  eq(timeTickStride(6, 44) < Math.ceil(70 / 6), true, "more time labels than the old fixed 64 px spacing");
  eq(timeTickStride(60, 44), 1, "wide candles can label every candle");
  eq(priceTicks(150, 153.5, 300, labelGaps(12).price).length > priceTicks(150, 153.5, 300, 33).length, true, "more price labels than the old 30 px spacing");
}
console.log("label fit ok");

// Time labels fall on round clock times: the label step is the smallest round duration
// (1, 2, 5, 10, 15, 30, 60, 120, 240 min) that still fits, aligned to the ET clock.
{
  eq(timeTickMinutes(6, 44, 1), 10, "1m candles 6 px apart: a label every 10 minutes, not every 8");
  eq(timeTickMinutes(60, 44, 1), 1, "wide 1m candles: every minute");
  eq(timeTickMinutes(6, 44, 5), 60, "5m candles: hourly labels (40 min needed, rounded up)");
  eq(timeTickMinutes(6, 44, 15), 120, "15m candles: every 2 hours");
  eq(timeTickMinutes(2, 44, 15), null, "too dense for 4-hour steps: caller falls back to a candle stride");
  const at = (h, m) => ({ time: Date.UTC(2026, 11, 1, h + 5, m), session: "2026-12-01" });   // ET = UTC-5 in December
  eq(onTimeTick(at(10, 0), 30), true, "10:00 ET is on a 30-minute tick");
  eq(onTimeTick(at(10, 15), 30), false, "10:15 ET is not");
  eq(onTimeTick(at(9, 30), 30), true, "the 09:30 open is on a 30-minute tick");
  eq(onTimeTick(at(9, 30), 60), false, "09:30 is not on an hourly tick");
}
console.log("time ticks ok");

// Review fixes: sub-cent ranges never repeat a label, and log scales space labels evenly on
// screen (in log space) instead of bunching linear round prices at the top of a wide range.
{
  const cents = priceTicks(499.985, 500.02, 400, 18);
  eq(cents.length > 0, true, "a 3.5-cent range still gets labels");
  eq(new Set(cents.map(p => p.toFixed(2))).size, cents.length, "no two labels format to the same cents");
  eq(cents.every((p, i) => i === 0 || p - cents[i - 1] >= 0.01 - 1e-9), true, "steps never go below one cent");

  const lo = 10, hi = 1000, h = 400, gap = 20;
  const lg = logPriceTicks(lo, hi, h, gap);
  const y = p => h * (Math.log(hi) - Math.log(p)) / (Math.log(hi) - Math.log(lo));
  const gaps = lg.slice(1).map((p, i) => y(lg[i]) - y(p));
  eq(lg.length >= 8, true, "a wide log range gets labels across its whole height");
  eq(lg.every((p, i) => i === 0 || p > lg[i - 1]), true, "log labels are ascending and unique");
  eq(Math.min(...gaps) >= gap * 0.6, true, "log labels never crowd together on screen");
  eq(lg.some(p => p < 30) && lg.some(p => p > 300), true, "labels cover the bottom and the top of the range");
  eq(new Set(lg.map(p => p.toFixed(2))).size, lg.length, "log labels do not repeat when shown to the cent");
  const linear = priceTicks(lo, hi, h, gap);
  eq(linear.filter(p => p < 100).length < lg.filter(p => p < 100).length, true, "log spacing puts more labels in the low decade than linear does");
}
{
  const narrow = logPriceTicks(118, 250, 500, 19);
  const steps = new Set(narrow.slice(1).map((p, i) => +(p - narrow[i]).toFixed(4)));
  eq(steps.size, 1, "a narrow log range (under 3x) uses one round step, like linear");
  const yl = p => 500 * (Math.log(250) - Math.log(p)) / (Math.log(250) - Math.log(118));
  eq(Math.min(...narrow.slice(1).map((p, i) => yl(narrow[i]) - yl(p))) >= 19 - 1e-6, true, "even at the top of a log axis the labels keep the gap");
}
console.log("review fixes ok");
