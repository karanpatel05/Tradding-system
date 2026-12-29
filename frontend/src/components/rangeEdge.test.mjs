import assert from "node:assert/strict";
import test from "node:test";

import { capText, confirmText, inputLabel, limitText } from "./capEdit.js";
import { shortName } from "./journalData.js";
import { LIMIT_WARNING, MAIN_NOT_LIMITED, ZERO_WARNING, movedText, pairView, priceRecordText, switchNote } from "./rangeEdge.js";

const PAIR = { key: "qqq_both", known: true, limit: 3, follows_main: false, used_by_main: 1, room: 2, max_loss_today: 240 };

test("the limit for both: set, following, zero, none, unknown", () => {
  assert.equal(pairView(null), null, "the main spread is the only QQQ strategy");
  assert.deepEqual(pairView(PAIR), { limit: "At most 3 spreads per day", zero: null, follows: null, loss: "Most both can lose today: $240.00, before fees", full: false, tight: false });
  assert.equal(pairView({ ...PAIR, limit: 1 }).limit, "At most 1 spread per day");
  assert.match(pairView({ ...PAIR, follows_main: true }).follows, /main spread/);
  assert.equal(pairView({ ...PAIR, limit: 0, room: 0 }).full, false, "a limit of 0 isn't the main spread's doing");
  assert.equal(pairView({ ...PAIR, limit: null, room: null }).limit, "No limit");
  assert.equal(pairView({ ...PAIR, max_loss_today: 0 }).loss, "Most both can lose today: $0.00, before fees");
});

test("an unknown number never reads as 0, as no limit or as no room", () => {
  const v = pairView({ key: "qqq_both", known: false, limit: null, follows_main: null, used_by_main: null, room: null, max_loss_today: null });
  assert.match(v.limit, /^Unknown/);
  assert.match(v.loss, /unknown$/);
  assert.equal(v.full, false);
  assert.equal(v.follows, null);
  assert.match(pairView({ ...PAIR, max_loss_today: null, room: null }).loss, /unknown$/);
});

test("the main spread using all of a real limit, and the warning when switching on", () => {
  const full = { ...PAIR, limit: 1, room: 0 };
  assert.equal(pairView(full).full, true);
  assert.equal(pairView({ ...full, room: null }).full, false);
  // Limit 1 on a day the main spread didn't trade: room today, but never for both.
  assert.deepEqual([pairView({ ...PAIR, limit: 1, used_by_main: 0, room: 1 }).full, pairView({ ...PAIR, limit: 1, used_by_main: 0, room: 1 }).tight], [false, true]);
  assert.equal(pairView({ ...PAIR, limit: null, room: null }).tight, false);
  assert.equal(pairView({ ...PAIR, known: false, limit: 1, room: null }).tight, false);
  const off = { key: "qqq_range_edge", controls: { running: false } };
  assert.equal(switchNote(off, full), LIMIT_WARNING);
  assert.equal(switchNote(off, PAIR), null);
  assert.equal(switchNote(off, null), null);
  assert.equal(switchNote({ ...off, controls: { running: true } }, full), null, "not when switching off");
  assert.equal(switchNote({ ...off, key: "qqq_credit_spread" }, full), null);
});

test("a moved strike", () => {
  assert.equal(movedText({ moved_by: 1 }), "Sold one strike further out, so it doesn't share a contract with the main spread.");
  assert.match(movedText({ today: { moved_by: 2 } }), /two strikes/);
  for (const s of [null, {}, { moved_by: null }, { moved_by: 0 }]) assert.equal(movedText(s), null);
});

test("the price record: below, above, the same, and the days it couldn't be sold", () => {
  const r = { days: 7, to: "2027-01-21", gap_cents: 1.4, no_credit_days: 2, not_comparable: 1 };
  assert.equal(priceRecordText(r), "Real prices so far: 7 days to Jan 21, 2027, on average 1.4¢ below the backtest. "
    + "2 days couldn't have been sold at all and aren't in the average. 1 day couldn't be compared.");
  assert.match(priceRecordText({ ...r, gap_cents: -0.6 }), /0\.6¢ above/);
  assert.match(priceRecordText({ ...r, gap_cents: 0 }), /the same as the backtest/);
  assert.match(priceRecordText({ ...r, gap_cents: null }), /unknown amount/);
  const none = priceRecordText({ days: 0, to: "2027-01-05", gap_cents: null, no_credit_days: 1, not_comparable: 0 });
  assert.match(none, /no day could be compared.*1 day couldn't have been sold at all and isn't/);
  assert.doesNotMatch(none, /¢/);
  assert.equal(priceRecordText(null), null);
});

test("the first save says what it changes for good", () => {
  const first = confirmText({ cap: null, next: 3, unit: "spreads per day", applies: "next entry", both: true });
  assert.match(first[0], /both QQQ spreads together to 3 spreads per day\?.*stops following.*not removed/);
  assert.match(confirmText({ cap: 3, next: 0, unit: "spreads per day", both: true })[0], /from 3 spreads per day to 0 \(no range-edge entries\)\?/);
});

test("the two QQQ strategies have different short names", () => {
  assert.equal(shortName("qqq_credit_spread", "x"), "QQQ");
  assert.equal(shortName("qqq_range_edge", "x"), "QQQ edge");
});

test("a limit of 0 stops range-edge only, and every place says that the main spread goes on", () => {
  const zero = { ...PAIR, limit: 0, room: 0 };
  // The card, and the figure in the editor.
  assert.equal(pairView(zero).limit, "No range-edge entries");
  assert.equal(pairView(zero).zero, MAIN_NOT_LIMITED);
  assert.match(MAIN_NOT_LIMITED, /main spread isn't limited by this.*press Pause on it/);
  // The editor's label, its history and the confirm step.
  assert.match(inputLabel(true), /0 stops range-edge only, not the main spread/);
  assert.equal(limitText(0, "spreads per day"), "No range-edge entries");
  for (const cap of [null, 2]) {
    const lines = confirmText({ cap, next: 0, unit: "spreads per day", both: true });
    assert.match(lines[0], /to 0 \(no range-edge entries\)\?/);
    assert.equal(lines[1], MAIN_NOT_LIMITED);
    assert.doesNotMatch(lines.join(" "), /No new entries/);
  }
  assert.doesNotMatch(confirmText({ cap: 0, next: 2, unit: "spreads per day", both: true }).join(" "), /isn't limited/);
  // Switching range-edge on.
  assert.equal(switchNote({ key: "qqq_range_edge", controls: { running: false } }, zero), ZERO_WARNING);
  // Following the main spread, 0 is its own cap, and that does stop both. A strategy's own cap too.
  assert.deepEqual([pairView({ ...zero, follows_main: true }).limit, pairView({ ...zero, follows_main: true }).zero], ["No new entries", null]);
  assert.equal(capText(0, "spreads per day"), "No new entries");
  assert.match(inputLabel(false), /0 stops new entries/);
  assert.equal(pairView({ ...PAIR, known: false, limit: 0 }).zero, null);
});
