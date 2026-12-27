import assert from "node:assert/strict";
import test from "node:test";

import { healthRows, overallTone, scheduleRows } from "./overviewData.js";

const xsp = { key: "xsp_iron_fly", name: "XSP 0DTE Iron Fly", ready: true,
  controls: { state: "running", label: "Running", running: true }, session: { phase: "in_position" } };

test("schedule: state words and ET times from the server's schedule, no money", () => {
  const details = { xsp_iron_fly: { phase: "in_position", session: { scheduled: [
    { kind: "entry", at: "2026-12-23T09:45:00-05:00", skipped: false },
    { kind: "expiry", at: "2026-12-23T16:00:00-05:00", hold_to_expiry: true },
  ] } } };
  const [row] = scheduleRows([xsp], details);
  assert.deepEqual(row, { key: "xsp_iron_fly", name: "XSP 0DTE Iron Fly", state: "Running · in position", cls: row.cls, entry: "09:45", exit: "Expiry 16:00" });
  assert.equal(Object.values(row).some((v) => /\$/.test(String(v))), false);
});

test("schedule: without details it shows the state and dashes; idle phases are not repeated", () => {
  const paused = { ...xsp, controls: { state: "paused", label: "Paused", running: false }, session: { phase: "idle" } };
  const [row] = scheduleRows([paused], {});
  assert.equal(row.state, "Paused");
  assert.equal(row.entry, "—");
  assert.equal(row.exit, "—");
});

test("trading row: no reason from the server is said plainly", () => {
  const rows = healthRows({ mode: "live", status: { trader: false }, alpaca: null, tastytrade: null, feedConnected: false, snapshot: null, notices: [] });
  assert.equal(rows.find((r) => r.key === "trading").text, "Not trading: the server gave no reason");
});

test("health: each signal's tone and text; loading shows Checking…", () => {
  const ok = healthRows({
    mode: "live",
    status: { live_orders_enabled: true },
    alpaca: { mode: "live", host_ok: true, status: "ok" },
    tastytrade: { serving: "tastytrade", configured: true },
    feedConnected: true,
    snapshot: "09:30 ET · $128,019.26",
    notices: [],
  });
  assert.deepEqual(ok.map((r) => r.tone), ["ok", "ok", "ok", "ok", "ok", "ok"]);
  assert.equal(overallTone(ok), "ok");
  const loading = healthRows({ mode: "unknown", status: null, alpaca: null, tastytrade: null, feedConnected: false, snapshot: undefined, notices: undefined });
  assert.equal(loading[0].text, "Checking…");
  assert.equal(loading.find((r) => r.key === "orders").text, "Unknown");
  assert.equal(overallTone(loading), "idle");
});

test("health: a locked broker is bad, an idle feed or a notice is a warning", () => {
  const rows = healthRows({
    mode: "live", status: { live_orders_enabled: false },
    alpaca: { mode: "paper", host_ok: false, status: "ok" },
    tastytrade: { serving: null, configured: true }, feedConnected: false,
    snapshot: null, notices: [{ text: "QQQ shares open" }],
  });
  const by = Object.fromEntries(rows.map((r) => [r.key, r]));
  assert.equal(by.broker.tone, "bad");
  assert.equal(by.data.tone, "warn");
  assert.equal(by.orders.text, "Simulated (no broker orders)");
  assert.equal(by.snapshot.text, "Not taken yet (09:30 ET)");
  assert.equal(by.notices.text, "1 open");
  assert.equal(overallTone(rows), "bad");
});

test("order routing: simulated is a warning on a live (or unknown) account, fine on paper", () => {
  const base = { alpaca: null, tastytrade: null, feedConnected: true, snapshot: null, notices: [] };
  const live = healthRows({ ...base, mode: "live", status: { live_orders_enabled: false } }).find((r) => r.key === "orders");
  assert.equal(live.tone, "warn");
  assert.equal(live.text, "Simulated (no broker orders)");
  const unknown = healthRows({ ...base, mode: "unknown", status: { live_orders_enabled: false } }).find((r) => r.key === "orders");
  assert.equal(unknown.tone, "warn");
  const paper = healthRows({ ...base, mode: "paper", status: { live_orders_enabled: false } }).find((r) => r.key === "orders");
  assert.equal(paper.tone, "ok");
  const on = healthRows({ ...base, mode: "live", status: { live_orders_enabled: true } }).find((r) => r.key === "orders");
  assert.equal(on.tone, "ok");
});

test("trading row: observer is bad, blocked entries a warning; data shows the plain reason", () => {
  const base = { mode: "live", alpaca: null, feedConnected: false, snapshot: null, notices: [] };
  const obs = healthRows({ ...base, status: { trader: false, trader_reason: "live DB already held", live_orders_enabled: true }, tastytrade: null });
  assert.equal(obs.find((r) => r.key === "trading").tone, "bad");
  assert.match(obs.find((r) => r.key === "trading").text, /live DB already held/);
  assert.equal(overallTone(obs), "bad");
  const blocked = healthRows({ ...base, status: { trader: true, entries_blocked: "morning recheck failed", live_orders_enabled: true }, tastytrade: null });
  assert.equal(blocked.find((r) => r.key === "trading").tone, "warn");
  const revoked = healthRows({ ...base, status: { trader: true, live_orders_enabled: true }, tastytrade: { serving: null, configured: true, reason: "grant revoked" } });
  assert.equal(revoked.find((r) => r.key === "data").text, "Tastytrade · grant revoked");
});
