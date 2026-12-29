// Dashboard-editable live caps (ADR-0025): pure helpers for the cap editor.
import { MAIN_NOT_LIMITED, NO_EDGE_ENTRIES } from "./rangeEdge.js";

// "1 fly per day", "3 spreads per day"; 0 means no new entries.
export function capText(cap, unit) {
  if (cap == null) return "—";
  if (cap === 0) return "No new entries";
  const many = String(unit || "").replace(/ per day$/, "") || "units";
  const one = many === "flies" ? "fly" : many.endsWith("s") ? many.slice(0, -1) : many;
  return `${cap} ${cap === 1 ? one : many} per day`;
}

// The same for the limit for both QQQ spreads: 0 stops range-edge only, and null means that
// none is saved.
export const limitText = (v, unit) => (v == null ? "the main spread's limit" : v === 0 ? NO_EDGE_ENTRIES : capText(v, unit));
export const inputLabel = (both) => (both ? "New limit for both (whole number, 0 stops range-edge only, not the main spread)"
  : "New cap (whole number, 0 stops new entries)");

// The typed value: a whole number ≥ 0, no ceiling. Returns {value} or {error}.
export function parseCap(input) {
  const text = String(input ?? "").trim();
  if (text === "") return { error: "Enter a whole number" };
  if (!/^\d+$/.test(text)) return { error: "Whole numbers of 0 or more only" };
  const value = Number(text);
  if (!Number.isSafeInteger(value)) return { error: "That number is too large" };
  return { value };
}

// The server's "applies" field, as a sentence.
export function appliesText(applies) {
  if (applies === "today's entry") return "Applies to today's entry";
  if (applies === "next entry") return "Applies from the next entry; an entry already sized today keeps its size";
  return null;
}

// What the confirm step says before a real-money cap change.
export function confirmText({ name, cap, next, unit, applies, both = false }) {
  const both0 = (v) => (v === 0 ? "0 (no range-edge entries)" : capText(v, unit));
  const lines = [
    !both ? `Change ${name || "this strategy"}'s cap from ${capText(cap, unit)} to ${capText(next, unit)}?`
      : cap == null ? `Set the limit for both QQQ spreads together to ${both0(next)}? It then stops following the main spread's limit, and can be changed but not removed.`
      : `Change the limit for both QQQ spreads together from ${both0(cap)} to ${both0(next)}?`,
    ...(both && next === 0 ? [MAIN_NOT_LIMITED] : []),
    "Open positions and entries already sent stay as they are; lowering it closes nothing.",
  ];
  const when = appliesText(applies);
  if (when) lines.push(`${when}.`);
  return lines;
}

// An error from PUT …/cap, as text for the editor.
export function capErrorText(err, what = "cap") {
  if (!err) return null;
  if (err.status === 409) return `The ${what} was changed meanwhile. Check the current value and confirm again.`;
  if (err.status === 401) return "Your session ended. Log in again.";
  if (err.status === 403) return "This address isn't allowed to change caps (origin check).";
  return err.message || "Could not save the cap";
}

// Cap times from the server are UTC; some arrive without an offset ("…T00:46:52"), which
// the browser would read as local time. Treat a time with no offset as UTC.
export function serverTime(iso) {
  if (!iso) return null;
  const text = String(iso);
  const hasZone = /(Z|[+-]\d{2}:?\d{2})$/i.test(text);
  const d = new Date(hasZone ? text : `${text}Z`);
  return Number.isNaN(d.getTime()) ? null : d;
}
