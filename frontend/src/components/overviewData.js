// Pure helpers for the account-only Overview: Today's schedule and System health.
import { brokerStatus, liveOrdersOf } from "./accountMode.js";
import { scheduledMinutes, strategyStatus } from "./strategyData.js";

const hhmm = (m) => (Number.isFinite(m) ? `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}` : "—");

// One row per strategy: name, state words, entry and exit times. No money figures (those
// live on Positions for today and Strategies for history).
export function scheduleRows(strategies, details = {}) {
  return (strategies || []).map((s) => {
    const sched = scheduledMinutes(details[s.key]?.session?.scheduled);
    const phase = details[s.key]?.phase || s.session?.phase;
    const state = strategyStatus(s).label;
    return {
      key: s.key,
      name: s.name,
      state: phase && !/^(idle|stopped)$/i.test(phase) ? `${state} · ${String(phase).replace(/_/g, " ")}` : state,
      cls: strategyStatus(s).cls,
      entry: sched ? hhmm(sched.entry) : "—",
      exit: sched ? `${sched.exitLabel ? `${sched.exitLabel} ` : ""}${hhmm(sched.exit)}` : "—",
    };
  });
}

const TONE_RANK = { ok: 0, idle: 1, warn: 2, bad: 3 };

// The health rows: {key, label, tone (ok|idle|warn|bad), text, link?}. Each input may be
// null while loading; a row is then "idle" with "Checking…".
export function healthRows({ mode, status, alpaca, tastytrade, feedConnected, snapshot, notices }) {
  const rows = [];
  const broker = alpaca ? brokerStatus(alpaca, mode) : null;
  rows.push({ key: "broker", label: "Broker", link: "API",
    tone: !broker ? "idle" : broker.tone === "live" ? "ok" : broker.tone === "down" ? "bad" : "warn",
    text: broker ? broker.text : "Checking…" });
  // The trader itself: an observer (live refused to start) or blocked entries is never OK.
  rows.push({ key: "trading", label: "Trading", link: "Strategies",
    tone: status == null ? "idle" : status.trader === false ? "bad" : status.entries_blocked ? "warn" : "ok",
    text: status == null ? "Checking…"
      : status.trader === false ? `Not trading: ${status.trader_reason || "the server gave no reason"}`
      : status.entries_blocked ? `New entries blocked: ${status.entries_blocked}`
      : status.trader_note || "Running" });
  const serving = tastytrade?.serving === "tastytrade";
  // A plain reason (revoked grant, bad secret…) when the server gives one.
  const ttReason = tastytrade?.reason || status?.tastytrade?.reason || null;
  rows.push({ key: "data", label: "Market data", link: "API",
    tone: tastytrade == null ? "idle" : serving && feedConnected ? "ok" : tastytrade.configured ? "warn" : "bad",
    text: tastytrade == null ? "Checking…" : serving ? (feedConnected ? "Tastytrade · streaming" : "Tastytrade · feed offline") : ttReason ? `Tastytrade · ${ttReason}` : tastytrade.configured ? "Tastytrade · idle" : "Not configured" });
  const live = liveOrdersOf(status);
  // Live account with routing off trades nothing: a warning, never "OK". Paper: fine.
  rows.push({ key: "orders", label: "Order routing", link: "API",
    tone: live == null ? "idle" : !live && mode !== "paper" ? "warn" : "ok",
    text: live == null ? "Unknown" : live ? "Orders go to the broker" : "Simulated (no broker orders)" });
  rows.push({ key: "snapshot", label: "Today's fund snapshot", link: "Allocation",
    tone: snapshot === undefined ? "idle" : snapshot ? "ok" : "idle",
    text: snapshot === undefined ? "Checking…" : snapshot ? snapshot : "Not taken yet (09:30 ET)" });
  const n = Array.isArray(notices) ? notices.length : 0;
  rows.push({ key: "notices", label: "Notices", link: "Journal",
    tone: n ? "warn" : "ok", text: n ? `${n} open` : "None" });
  return rows;
}

// The worst tone across rows, for the one status dot in the sidebar.
export function overallTone(rows) {
  return (rows || []).reduce((worst, r) => (TONE_RANK[r.tone] > TONE_RANK[worst] ? r.tone : worst), "ok");
}
