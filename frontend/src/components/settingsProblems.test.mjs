import assert from "node:assert/strict";
import test from "node:test";
import { healthRows, overallTone } from "./overviewData.js";
import { problemText, settingsRow } from "./settingsProblems.js";

const p = (over) => ({ setting: null, line: null, used: null, text: null, blocks: [], ...over });
const rows = (status) => healthRows({ mode: "live", status: { trader: true, ...status }, alpaca: null, tastytrade: null, feedConnected: true, snapshot: null, notices: [] });
const row = (status, key) => rows(status).find((r) => r.key === key);

test("each problem: the setting, what the app does without it, and what it blocks", () => {
  const cases = [
    [{ setting: "QQQ_SPREAD_GRACE_MINUTES", used: "default used", blocks: ["QQQ"] }, "QQQ_SPREAD_GRACE_MINUTES can't be used, so the app uses its default. No new QQQ trades."],
    [{ setting: "XSP_FLY_FLATTEN_ON_DAILY_LOSS", used: "treated as on", blocks: ["XSP"] }, "XSP_FLY_FLATTEN_ON_DAILY_LOSS can't be used, so it's treated as on. No new XSP trades."],
    [{ setting: "QQQ_SPREAD_HOLD_TO_EXPIRY", used: "treated as hold to expiry", blocks: ["QQQ"] }, "QQQ_SPREAD_HOLD_TO_EXPIRY can't be used, so it's treated as hold to expiry. No new QQQ trades."],
    [{ setting: "MAX_STRATEGIES", used: "default used" }, "MAX_STRATEGIES can't be used, so the app uses its default. It doesn't block trading."],
    [{ setting: "TT_REFRESH_TOKEN", used: "line ignored", blocks: ["QQQ", "XSP"] }, "TT_REFRESH_TOKEN can't be used, so the app ignores the line. No new QQQ or XSP trades."],
    [{ setting: "QQQ_SPREAD_MAX_SPREADS", used: "treated as 0", blocks: ["QQQ"] }, "QQQ_SPREAD_MAX_SPREADS can't be used, so it's treated as 0. No new QQQ trades."],
    [{ line: 12, blocks: ["QQQ", "XSP"] }, "Line 12 of the settings file can't be read. No new QQQ or XSP trades."],
    [{ text: "QQQ_SPREAD_FINAL_CLOSE_SECONDS and QQQ_SPREAD_CLOSE_DEADLINE_SECONDS don't fit together", used: "defaults used", blocks: ["QQQ"] }, "QQQ_SPREAD_FINAL_CLOSE_SECONDS and QQQ_SPREAD_CLOSE_DEADLINE_SECONDS don't fit together, so the app uses its defaults for them. No new QQQ trades."],
  ];
  for (const [problem, text] of cases) assert.equal(problemText(p(problem)), text);
});

test("a bad cap that a saved one replaces isn't called 0", () => {
  const text = problemText(p({ setting: "QQQ_SPREAD_MAX_SPREADS", used: "treated as 0" }));
  assert.equal(text, "QQQ_SPREAD_MAX_SPREADS can't be used. The cap saved on the dashboard is used.");
});

test("no row when the list is empty, missing or not a list", () => {
  for (const settings_problems of [undefined, null, [], {}, "x", [null, 3]]) {
    assert.equal(settingsRow({ settings_problems }), null);
    assert.deepEqual(rows({ settings_problems }).map((r) => r.key), ["broker", "trading", "data", "snapshot", "notices"]);
  }
  assert.equal(settingsRow(null), null);
});

test("the Settings row comes after Trading, warns, and says how to fix it once", () => {
  const status = { settings_problems: [p({ setting: "A", used: "default used", blocks: ["QQQ"] }), p({ setting: "B", used: "default used" })] };
  assert.deepEqual(rows(status).map((r) => r.key).slice(0, 3), ["broker", "trading", "settings"]);
  const settings = row(status, "settings");
  assert.equal(settings.text, "2 problems");
  assert.equal(settings.lines.length, 2);
  assert.equal(settings.fix, "Fix these lines in the settings file, then restart through SYSTEM MAINTAINENCE. Kill, closes and stops still work."); // trader: true
  assert.equal(overallTone([settings]), "warn");
});

test("Kill is only promised by a service that is trading", () => {
  const settings_problems = [p({ setting: "APCA_API_KEY_ID", used: "line ignored", blocks: ["QQQ", "XSP"] })];
  const fix = (extra) => settingsRow({ settings_problems, ...extra }).fix;
  assert.match(fix({ trader: true }), /MAINTAINENCE\. Kill, closes and stops still work\.$/);
  assert.match(fix({ trader: false }), /Kill can't send orders from here right now: if anything is open, close it in Alpaca's own app\.$/);
  assert.doesNotMatch(fix({ trader: false }), /still work/);
  for (const trader of [undefined, null, "true", 1]) assert.match(fix({ trader }), /MAINTAINENCE\.$/, String(trader));
  // A service that can't trade says so first, whatever the settings block.
  assert.match(row({ trader: false, trader_reason: "no usable key", settings_problems, entries_blocked: "x", entries_blocked_by_settings: ["QQQ", "XSP"] }, "trading").text, /^Not trading: no usable key$/);
});

test("one problem about two settings is still two lines to fix", () => {
  assert.match(settingsRow({ settings_problems: [p({ text: "A and B don't fit together", used: "defaults used" })] }).fix, /^Fix these lines /);
});

test("Kill is only mentioned when something is blocked", () => {
  assert.equal(settingsRow({ trader: true, settings_problems: [p({ setting: "A", used: "default used" })] }).fix, "Fix the line in the settings file, then restart through SYSTEM MAINTAINENCE.");
});

test("Trading: short when settings alone block, any other reason in full", () => {
  const settings_problems = [p({ setting: "A", used: "default used", blocks: ["QQQ"] })];
  const long = "bad settings: A (default used). No new QQQ entries until that is fixed";
  assert.equal(row({ settings_problems, entries_blocked: long, entries_blocked_by_settings: ["QQQ"] }, "trading").text, "New QQQ trades blocked by a settings problem (see Settings)");
  assert.equal(row({ settings_problems: [...settings_problems, ...settings_problems], entries_blocked: long, entries_blocked_by_settings: ["QQQ", "XSP"] }, "trading").text, "New QQQ and XSP trades blocked by settings problems (see Settings)");
  assert.equal(row({ settings_problems, entries_blocked: "the morning check failed" }, "trading").text, "New entries blocked: the morning check failed");
  // Never points at a row that isn't there.
  assert.equal(row({ entries_blocked: long, entries_blocked_by_settings: ["QQQ"] }, "trading").text, "New entries blocked: " + long);
  assert.equal(row({ settings_problems, entries_blocked: long, entries_blocked_by_settings: ["QQQ"] }, "trading").tone, "warn");
});

test("wording the page doesn't know yet is still shown", () => {
  assert.equal(problemText(p({ setting: "A", used: "something new", blocks: ["XSP"] })), "A can't be used (something new). No new XSP trades.");
  assert.equal(problemText(p({ text: 5 })), "A line in the settings file can't be used. It doesn't block trading.");
  assert.equal(problemText(p({})), "A line in the settings file can't be used. It doesn't block trading.");
});
