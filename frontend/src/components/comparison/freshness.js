// How current the comparison is. Every field is optional: a file published before they
// existed has none, and null means unknown. Unknown is never shown as up to date.
import { formatDay } from "./comparisonData.js";

export const hasDates = (strategies) => (strategies || []).some((s) => s.checked_through);

// Days inside a strategy's range that couldn't be tested because data was missing:
// a count, or null when its records can't tell.
export const missingCount = (s) => (Array.isArray(s?.missing_days) ? s.missing_days.length : null);

const joinNames = (names) => (names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`);

// The amber notes: the server's own sentence, or "behind" when it sent none. Strategies
// with the same note share one line.
export function freshnessNotes(strategies) {
  const byText = new Map();
  for (const s of strategies || []) {
    const text = s.status_note || (s.behind === true
      ? `Behind: data through ${s.checked_through ? formatDay(s.checked_through) : "an unknown date"}.` : null);
    if (text) byText.set(text, [...(byText.get(text) || []), s.name]);
  }
  return [...byText].map(([text, names]) => ({ names: joinNames(names), text }));
}

// The banner when no newer data has been published for a while, else null.
export function staleText(data) {
  if (data?.stale !== true) return null;
  const through = data.expected_through || data.data_through;
  return `These results are out of date. The last update covered ${formatDay(through)}, and newer trading days are not included.`;
}
