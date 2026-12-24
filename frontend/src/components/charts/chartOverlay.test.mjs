import assert from "node:assert/strict";
import test from "node:test";

import { activeStrategies, badgeModel, bannerBadge, entryTimes, lineStyle, overlayLines, pnlByBar, seriesStrategy, shortName } from "./chartOverlay.js";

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
  assert.equal(seriesStrategy(ov).key, "qqq_credit_spread");
  assert.equal(seriesStrategy({ strategies: [xspNone] }), null);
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
