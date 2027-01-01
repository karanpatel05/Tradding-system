// Made-up answers in the shape the real calendar gives for each state of a QQQ trade.
import assert from "node:assert/strict";
import test from "node:test";
import { monthTotal } from "../journalData.js";
import { calendarReader, cellOf, dayOf, daysOf, figuresOf, holdingNow, morningOf, noteOf, nyToday, otherOf, periodOf, recentFrom, withHolding } from "./accountDays.js";

const M = "qqq_credit_spread", E = "qqq_range_edge", X = "xsp_iron_fly";
const by = (key, pnl, status = "settled", unpriced_count = 0) => ({ key, name: key, pnl, status, unpriced_count });
const row = (date, realized_pnl, open_count, by_strategy, extra = {}) => ({ date, realized_pnl, unpriced_count: 0, closed_count: 0, open_count, by_strategy, ...extra });
const HELD = row("2027-01-05", 0, 2, []);
const PROVISIONAL = row("2027-01-05", 32.92, 2, [by(M, 32.92, "provisional")], { pnl_status: "provisional" });
const UNBOOKED = row("2027-01-05", null, 2, [by(M, null, "settled", 1)], { unpriced_count: 1 });
const BOOKED = row("2027-01-05", 2.84, 0, [by(M, 2.84)], { closed_count: 2 });
const T = "2027-01-05";
const has = (...keys) => new Map(keys.map((k) => [k, "open"]));

test("an open trade is never $0, and never hides a result that is known", () => {
  assert.deepEqual([dayOf(HELD).pnl, dayOf(HELD).open], [null, true]);
  assert.deepEqual([dayOf(PROVISIONAL).pnl, dayOf(PROVISIONAL).open, dayOf(PROVISIONAL).provisional], [32.92, false, true], "held to expiry: its legs are still open in the records");
  assert.deepEqual([dayOf(UNBOOKED).pnl, dayOf(UNBOOKED).open, dayOf(UNBOOKED).unpriced], [null, false, 1]);
  assert.deepEqual([dayOf(BOOKED).pnl, dayOf(BOOKED).open], [2.84, false]);
});

test("one trade booked, the other still open", () => {
  const mixed = dayOf(row(T, 2.84, 2, [by(M, 2.84)], { closed_count: 2 }));
  assert.deepEqual([mixed.pnl, mixed.open], [2.84, true]);
  assert.deepEqual(cellOf(mixed, M, { today: T, holding: has(E) }), { pnl: 2.84, provisional: false, unpriced: 0 });
  assert.deepEqual(cellOf(mixed, E, { today: T, holding: has(E) }), { why: "open" });
  assert.deepEqual(cellOf(mixed, X, { today: T, holding: has(E) }), { why: "no trade" });
  for (const ctx of [{ today: T, holding: null }, { today: "2027-01-06", holding: has() }])
    assert.deepEqual(cellOf(mixed, E, ctx), { why: "—" }, "whose it is isn't known, so nobody is said to have no trade");
  assert.equal(noteOf(periodOf([mixed])), "without what is still open");
  assert.equal(dayOf(row(T, 32.92, 4, [by(M, 32.92, "provisional")], { pnl_status: "provisional" })).open, true, "one held to expiry, one more open");
});

test("cells: a strategy without a trade says so, an unknown one too", () => {
  assert.deepEqual(cellOf(dayOf(BOOKED), E, { today: T, holding: has() }), { why: "no trade" });
  assert.deepEqual(cellOf(dayOf(UNBOOKED), M, { today: T, holding: has() }), { why: "not known" });
  assert.deepEqual(cellOf(dayOf({ date: T, realized_pnl: 5, closed_count: 1, open_count: 0 }), M), { why: "—" }, "an older server sends no split");
});

test("periods: only open trades, no trades and unknown ones have no figure", () => {
  assert.equal(monthTotal([HELD]).pnl, 0, "why the Journal's own total can't be used here");
  for (const rows of [[], [HELD], [UNBOOKED], [HELD, UNBOOKED]]) assert.equal(periodOf(rows.map(dayOf)).pnl, null);
  const days = daysOf({ days: [row("2027-01-04", 10.1, 0, [by(M, 10.1)]), row("2027-01-06", 0.2, 0, [by(M, 0.2)]), PROVISIONAL] });
  assert.deepEqual(days.map((d) => d.date), ["2027-01-06", "2027-01-05", "2027-01-04"]);
  assert.equal(periodOf(days).pnl, 43.22);
  assert.equal(periodOf(days).pnl, monthTotal(days.map((d) => d.row)).pnl, "the Journal's figure");
  assert.equal(noteOf(periodOf(days)), "1 day provisional");
  const all = [...days, dayOf({ ...UNBOOKED, date: "2027-01-07" }), dayOf({ ...HELD, date: "2027-01-08" })];
  assert.equal(periodOf(all).pnl, 43.22);
  assert.equal(noteOf(periodOf(all)), "1 day provisional, without 1 unknown trade and what is still open");
});

test("a real $0 result stays $0", () => {
  assert.equal(periodOf([dayOf(row(T, 0, 0, [by(M, 0)], { closed_count: 2 }))]).pnl, 0);
});

test("today, this month and since the first day", () => {
  const days = daysOf({ days: [row("2026-12-30", 20, 0, [by(M, 20)]), row("2027-01-04", -5, 0, [by(M, -5)]), HELD] });
  const f = figuresOf(days, T, has(M));
  assert.deepEqual([f.today.pnl, noteOf(f.today)], [null, "a trade is still open"]);
  assert.deepEqual([f.month.pnl, noteOf(f.month)], [-5, "without what is still open"]);
  assert.deepEqual([f.all.pnl, f.since], [15, "2026-12-30"]);
  const none = figuresOf([], T, has());
  assert.deepEqual([none.today.pnl, noteOf(none.today, "no trade yet"), none.since], [null, "no trade yet", null]);
  assert.equal(noteOf(figuresOf([], T, has(M)).today, "no trade yet"), "a trade is still open", "the list knows first");
});

test("what no column names goes under Other, so the columns add up", () => {
  const day = dayOf(row(T, 12, 0, [by(M, 10), by("unattributed", 5), by("old", -3)]));
  assert.equal(otherOf(day, [M]).pnl, 2);
  assert.equal(cellOf(day, M).pnl + otherOf(day, [M]).pnl, day.pnl);
  assert.equal(otherOf(dayOf(BOOKED), [M]), null);
});

test("the day is New York's", () => {
  assert.equal(nyToday(new Date("2027-01-06T03:00:00Z")), "2027-01-05");
});

test("the whole history is read once, then only the recent part, over what is there", async () => {
  assert.deepEqual([recentFrom("2027-01-05"), recentFrom("2027-03-31")], ["2026-12-01", "2027-02-01"]);
  let now = 0;
  const asked = [], answers = [[row("2026-11-20", 1, 0, [by(M, 1)]), row("2026-12-30", 2, 0, [by(M, 2)]), HELD], [row("2026-12-30", 3, 0, [by(M, 3)]), BOOKED]];
  const read = calendarReader(async (from) => { asked.push(from); return { days: answers[Math.min(asked.length, 2) - 1] }; }, () => now);
  assert.deepEqual((await read(T)).map((d) => d.pnl), [null, 2, 1]);
  assert.deepEqual((await read(T)).map((d) => [d.date, d.pnl]), [[T, 2.84], ["2026-12-30", 3], ["2026-11-20", 1]], "each day once, the newest answer");
  await read(T, 1);
  now = 61 * 60_000;
  await read(T, 1);
  assert.deepEqual(asked, ["2020-01-01", "2026-12-01", "2020-01-01", "2020-01-01"], "all of it again on Refresh and after an hour");
});

test("an open trade isn't hidden by another one that closed without a price", () => {
  const day = dayOf(row(T, null, 2, [by(M, null, "settled", 1)], { unpriced_count: 1, closed_count: 2 }));
  assert.equal(day.open, false, "the count alone can't tell");
  const ctx = { today: T, holding: has(E) };
  assert.equal(withHolding([day], T, ctx.holding)[0].open, true);
  assert.deepEqual(cellOf(day, E, ctx), { why: "open" });
  assert.equal(withHolding([day], T, has(M))[0].open, false, "closed at Alpaca, not booked: not said to be open");
  const part = dayOf(row(T, -40, 3, [by(X, -40)], { closed_count: 1 }));
  assert.equal(cellOf(part, X, { today: T, holding: has(X) }).open, true, "one leg stopped, the rest open");

  assert.equal(withHolding([dayOf(PROVISIONAL)], T, has(M))[0].open, false);
});

test("held to expiry in the money: the full loss counts at once, and says it isn't final", () => {
  const loss = row(T, -67.08, 2, [by(M, -67.08, "provisional")], { pnl_status: "provisional" });
  const days = daysOf({ days: [loss, { ...PROVISIONAL, date: "2027-01-04" }, row("2027-01-06", 5, 0, [by(M, 5)])] });
  const f = figuresOf(days, T, has());
  assert.deepEqual([f.today.pnl, noteOf(f.today)], [-67.08, "provisional"]);
  assert.deepEqual([f.month.pnl, noteOf(f.month)], [-29.16, "2 days provisional"]);
  assert.deepEqual([noteOf(days[1]), noteOf(days[0])], ["provisional", null]);
  assert.equal(cellOf(days[1], M, { today: T, holding: has() }).provisional, true);
});

test("after the close, not booked yet: open, never no trade; unread holdings are not known", () => {
  const list = (holdings) => [{ key: M, holdings }, { key: X, holdings: { available: true, open_legs: 0, pending_settlement: false } }];
  const evening = new Date("2027-01-05T21:02:00Z"), morning = new Date("2027-01-05T14:00:00Z");
  const past = { available: true, open_legs: 0, pending_settlement: true }, unread = { available: false, open_legs: null, pending_settlement: false };
  const cell = (holdings, key = M, now = evening) => cellOf(dayOf(HELD), key, { today: T, holding: holdingNow(list(holdings), now) });
  assert.deepEqual(cell(past), { why: "open" });
  assert.deepEqual(cell(past, X), { why: "no trade" });
  assert.deepEqual(cell(unread), { why: "not known" });
  assert.equal(holdingNow(list(past), morning).size, 0, "in the morning it is yesterday's trade");
  assert.equal(holdingNow(null), null);
  assert.equal(noteOf(figuresOf([], T, holdingNow(list(past), evening)).today, "no trade yet"), "no trade yet");
  // One closed without a price, the other past the close: the total still says that one is open.
  const day = dayOf(row(T, null, 2, [by(E, null, "settled", 1)], { unpriced_count: 1, closed_count: 2 }));
  assert.equal(withHolding([day], T, holdingNow(list(past), evening))[0].open, true);
  // Main provisional, range-edge not booked yet.
  const both = dayOf(row(T, 32.92, 4, [by(M, 32.92, "provisional")], { pnl_status: "provisional" }));
  assert.deepEqual(cellOf(both, E, { today: T, holding: new Map([[E, "pending"], [M, "pending"]]) }), { why: "open" });
  assert.equal(cellOf(both, M, { today: T, holding: new Map([[E, "pending"], [M, "pending"]]) }).open, undefined);
});

test("delivered shares: the strategy's own cell says that a part is still open", () => {
  const day = (rows) => dayOf(row("2027-01-04", 39.92, 1, rows, { closed_count: 2 }));
  assert.equal(cellOf(day([by(M, 39.92)]), M, { today: T, holding: has() }).open, true);
  assert.equal(cellOf(day([by(M, 29.92), by(E, 10)]), E, { today: T, holding: has() }).open, "maybe", "it isn't known whose they are");
  assert.equal(cellOf(day([by(M, 29.92), by(X, 10)]), X, { today: T, holding: has() }).open, undefined);
  assert.equal(cellOf(dayOf(BOOKED), M, { today: "2027-01-06", holding: has() }).open, undefined);
});

test("the results are read once more each day, and at 10 in the morning", () => {
  const at = ["2027-01-05T04:59:00Z", "2027-01-05T05:01:00Z", "2027-01-05T14:59:00Z", "2027-01-05T15:00:00Z", "2027-01-05T23:00:00Z"].map((x) => morningOf(new Date(x)));
  assert.deepEqual(at, ["2027-01-04 after", "2027-01-05 before", "2027-01-05 before", "2027-01-05 after", "2027-01-05 after"]);
});

test("while an entry runs nothing is said to be sure: the server can't tell what is held", () => {
  // 1 of 2 spreads filled, nothing recorded yet: no row for today, and the strategy's count is unknown.
  const list = [{ key: M, holdings: { available: true, open_legs: null, pending_settlement: false } }, { key: E, holdings: { available: true, open_legs: 0, pending_settlement: false } }];
  const holding = holdingNow(list, new Date("2027-01-05T15:31:00Z"));
  const f = figuresOf([], T, holding);
  for (const p of [f.today, f.month, f.all]) assert.equal(noteOf(p, "no trade yet"), "the app can't tell yet if there is a trade");
  const old = daysOf({ days: [row("2027-01-04", 10, 0, [by(M, 10)])] });
  assert.equal(noteOf(figuresOf(old, T, holding).month), "without what the app can't tell yet");
  // Range-edge is booked already, main's entry still runs.
  const [day] = withHolding([dayOf(row(T, 5, 0, [by(E, 5)], { closed_count: 2 }))], T, holding);
  assert.equal(noteOf(day), "without what the app can't tell yet");
  assert.deepEqual(cellOf(day, M, { today: T, holding }), { why: "not known" });
  assert.equal(noteOf(figuresOf([], T, has()).today, "no trade yet"), "no trade yet", "sure: nothing runs and nothing is held");
});
