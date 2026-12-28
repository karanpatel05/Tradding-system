import assert from "node:assert/strict";
import test from "node:test";

import { activeStrategies, badgeModel, bannerBadge, entryTimes, layoutTags, lineStyle, overlayBands, overlayLines, pnlByBar, secondHue, seriesStrategies, shortName, tagText } from "./chartOverlay.js";

const qqq = {
  key: "qqq_credit_spread", name: "QQQ First-Hour Credit Spread", state: "open", day: "2026-12-28",
  entry_time: "2026-12-28T15:30:12Z", close_time: "2026-12-28T21:00:00Z",
  pnl: { open: 12.5, realized: -0.32, total: 12.18, approximate: false, reason: null },
  lines: [
    { price: 520, kind: "short", label: "Short 520 P" },
    { price: 519, kind: "long", label: "Long 519 P" },
    { price: 519.62, kind: "breakeven", label: "Breakeven 519.62" },
  ],
  series: [{ t: "2026-12-28T15:31:00Z", total: 4 }, { t: "2026-12-28T15:33:00Z", total: -2 }],
};
const xspNone = { key: "xsp_iron_fly", name: "XSP 0DTE Iron Fly", state: "no_position", pnl: null, lines: [], series: [], entry_time: null };

test("badge: total with realized/open on hover, labelled like Positions", () => {
  const b = badgeModel(qqq);
  assert.equal(b.text, "QQQ Credit Spread: +$12.18");
  assert.match(b.title, /Realized \(after fees\) −\$0\.32/);
  assert.match(b.title, /Open \(before closing fees\) \$12\.50/);
  assert.equal(b.tone, "up");
});

test("badge: ≈ when approximate; — with the reason when unknown; the states", () => {
  assert.equal(badgeModel({ ...qqq, pnl: { ...qqq.pnl, approximate: true } }).text, "QQQ Credit Spread: ≈+$12.18");
  const unknown = badgeModel({ ...qqq, pnl: { open: null, realized: 0, total: null, approximate: false, reason: "short leg has no mark" } });
  assert.equal(unknown.text, "QQQ Credit Spread: —");
  assert.equal(unknown.title, "short leg has no mark");
  assert.equal(badgeModel(xspNone).text, "XSP Iron Fly: no position today");
  assert.match(badgeModel({ ...qqq, state: "expiring", pnl: { ...qqq.pnl, provisional: true } }).text, /· provisional$/);
  assert.match(badgeModel({ ...qqq, state: "expiring" }).title, /Provisional/);
  assert.match(badgeModel({ ...qqq, state: "open", pnl: { ...qqq.pnl, provisional: true } }).text, /· provisional$/);
  assert.match(badgeModel({ ...qqq, state: "settled", pnl: { ...qqq.pnl, open: 0, total: -40 } }).text, /−\$40\.00 · settled$/);
  assert.equal(badgeModel({ ...qqq, state: "settled", pnl: { ...qqq.pnl, total: -40 } }).tone, "down");
});

test("names, active strategies and lines", () => {
  assert.equal(shortName({ name: "XSP 0DTE Iron Fly" }), "XSP Iron Fly");
  const ov = { symbol: "QQQ", strategies: [qqq, xspNone] };
  assert.deepEqual(activeStrategies(ov).map((s) => s.key), ["qqq_credit_spread"]);
  const lines = overlayLines(ov);
  assert.deepEqual(lines.map((l) => l.kind), ["short", "long", "breakeven"]);
  assert.equal(lines[2].dash, lineStyle("breakeven").dash);
  assert.deepEqual(overlayLines({ symbol: "SPX", strategies: [] }), []);
  assert.deepEqual(overlayLines(null), []);
  assert.deepEqual(entryTimes(ov), [Date.parse("2026-12-28T15:30:12Z")]);
  assert.deepEqual(seriesStrategies(ov).map((s) => s.key), ["qqq_credit_spread"]);
  assert.deepEqual(seriesStrategies({ strategies: [xspNone] }), []);
});

test("P&L by bar: latest sample within the bar, nothing before the first or after the last", () => {
  const t0 = Date.parse("2026-12-28T15:30:00Z");
  const bars = [0, 1, 2, 3, 4, 5].map((i) => ({ time: t0 + i * 60e3 }));
  assert.deepEqual(pnlByBar(qqq.series, bars, 60e3), [null, 4, 4, -2, null, null]);
  assert.deepEqual(pnlByBar([], bars, 60e3), [null, null, null, null, null, null]);
  assert.deepEqual(pnlByBar([{ t: "bad", total: 1 }], bars, 60e3), [null, null, null, null, null, null]);
});

test("banner flag: a red badge for pin or shares, nothing otherwise", () => {
  assert.deepEqual(bannerBadge({ ...qqq, banner: "shares" }), { kind: "shares", text: "Shares open", title: "Open the notice at the top of the page" });
  assert.equal(bannerBadge({ ...qqq, banner: "pin" }).text, "Pin day");
  assert.equal(bannerBadge({ ...qqq, banner: null }), null);
  assert.equal(bannerBadge(qqq), null);
});

const fly = {
  key: "xsp_iron_fly", name: "XSP 0DTE Iron Fly", state: "open", entry_time: "2026-12-28T14:45:00Z", close_time: "2026-12-28T21:00:00Z",
  pnl: { open: 5, realized: 0, total: 5, approximate: false, reason: null },
  lines: [
    { price: 690, kind: "body", label: "Body 690" },
    { price: 685, kind: "wing", label: "Wing 685 P" },
    { price: 695, kind: "wing", label: "Wing 695 C" },
    { price: 687.6, kind: "breakeven", label: "Breakeven 687.60" },
    { price: 692.4, kind: "breakeven", label: "Breakeven 692.40" },
  ],
  series: [],
};

test("risk band: a spread between its strikes, a fly between its wings, from entry to close", () => {
  const [spread] = overlayBands({ strategies: [qqq] });
  assert.deepEqual(spread, { key: "qqq_credit_spread", lo: 519, hi: 520, start: Date.parse(qqq.entry_time), end: Date.parse(qqq.close_time) });
  const [b] = overlayBands({ strategies: [fly] });
  assert.equal(b.lo, 685); assert.equal(b.hi, 695);
  // No band without two distinct outer strikes, and none for no_position or SPX.
  assert.deepEqual(overlayBands({ strategies: [{ ...qqq, lines: qqq.lines.slice(0, 1) }] }), []);
  assert.deepEqual(overlayBands({ strategies: [xspNone] }), []);
  assert.deepEqual(overlayBands({ symbol: "SPX", strategies: [] }), []);
  const lines = overlayLines({ strategies: [fly] });
  assert.equal(lines.filter((l) => l.kind === "breakeven").length, 2);
  assert.equal(lines[0].start, Date.parse(fly.entry_time));
  // Strikes never reuse the candle colours; breakeven is the one accent.
  for (const k of ["short", "long", "body", "wing"]) assert.notEqual(lineStyle(k).color, lineStyle("breakeven").color);
  assert.ok(!["#f47a7a", "#4ade9a"].includes(lineStyle("short").color));
});

test("axis tag text: whole strikes with a code, breakeven as the price", () => {
  const [s, l, be] = overlayLines({ strategies: [qqq] });
  assert.equal(tagText(s), "520 S");
  assert.equal(tagText(l), "519 L");
  assert.equal(tagText(be), "519.62");
  assert.equal(tagText({ ...s, price: 520.5 }), "520.50 S");
  assert.equal(tagText({ price: 690, kind: "body", code: "B" }), "690 B");
});

test("axis tags never overlap each other or the last-price tag", () => {
  const tags = [{ key: "a", y: 100 }, { key: "b", y: 104 }, { key: "c", y: 110 }];
  const out = layoutTags(tags, { gap: 16, fixed: [130] });
  const ys = out.map((t) => t.ty);
  for (let i = 1; i < ys.length; i++) assert.ok(ys[i] - ys[i - 1] >= 16, ys.join());
  for (const y of ys) assert.ok(Math.abs(y - 130) >= 16, ys.join());
  assert.deepEqual(out.map((t) => t.key), ["a", "b", "c"]);
  // Packed at the bottom edge: they move up instead of off the chart.
  const low = layoutTags([{ y: 195 }, { y: 198 }], { gap: 16, bottom: 200 });
  assert.ok(low.every((t) => t.ty <= 200) && low[1].ty - low[0].ty >= 16);
  // Near the bottom with the countdown under the last price: never lands on either fixed tag.
  const both = layoutTags([{ y: 280 }, { y: 285 }], { gap: 18, bottom: 300, fixed: [282, 294] });
  for (const t of both) for (const f of [282, 294]) assert.ok(Math.abs(t.ty - f) >= 18, both.map((t) => t.ty).join());
  assert.ok(both[1].ty - both[0].ty >= 18);
  // Far apart: untouched.
  assert.deepEqual(layoutTags([{ y: 10 }, { y: 80 }], { gap: 16 }).map((t) => t.ty), [10, 80]);
});

test("badge parts for the pill: name, coloured figure, quiet note", () => {
  const b = badgeModel({ ...qqq, state: "settled", pnl: { ...qqq.pnl, open: 0, total: -25.16 } });
  assert.deepEqual([b.name, b.figure, b.note, b.tone], ["QQQ Credit Spread", "−$25.16", "settled", "down"]);
  const n = badgeModel(xspNone);
  assert.deepEqual([n.figure, n.note], [null, "no position today"]);
  assert.equal(badgeModel({ ...qqq, pnl: { ...qqq.pnl, total: null } }).figure, "—");
});

test("two QQQ spreads on one chart: the main one as before, range-edge in its own hue", () => {
  const edge = { ...qqq, key: "qqq_range_edge", name: "QQQ Range-Edge Credit Spread" };
  const alone = { strategies: [qqq] }, both = { strategies: [qqq, edge] };
  assert.deepEqual(overlayLines(both).slice(0, 3), overlayLines(alone));
  assert.deepEqual(overlayBands(both)[0], overlayBands(alone)[0]);
  const hue = secondHue("qqq_range_edge");
  assert.equal(secondHue("qqq_credit_spread"), null);
  assert.deepEqual(overlayLines(both).slice(3).map((l) => l.color), [hue.strike, hue.strike, hue.breakeven]);
  assert.equal(overlayBands(both)[1].fill, hue.band);
  assert.equal(new Set(overlayLines(both).map((l) => l.key)).size, 6);
  assert.deepEqual(seriesStrategies(both).map((s) => s.key), ["qqq_credit_spread", "qqq_range_edge"]);
});
