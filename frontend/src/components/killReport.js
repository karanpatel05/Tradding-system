// What the kill switch's reply means, for the banner under Emergency stop.
// "Fully flat" only when the broker reports zero exposure (fully_flat === true) AND the
// follow-up (#189, K1) found nothing to resolve. Any follow-up line means something still
// needs a look, whatever fully_flat says. Lines are shown as the server wrote them; one
// is tagged "alerted" only when the server says so (followup_alerted), never from its
// wording. The note says "re-checked" only when the server says a re-check is scheduled.
const UNEXPECTED = "The follow-up came back in an unexpected format; check the broker's positions and orders.";

export const nothingSent = (report) => Boolean(report?.nothing_sent);

export function killSummary(report) {
  if (!report) return null;
  if (report.error) return { tone: "error", headline: `Kill failed: ${report.error}`, lines: [], note: null };
  const present = report.followup !== undefined && report.followup !== null;
  const raw = present ? (Array.isArray(report.followup) ? report.followup : null) : [];
  const alertedOk = Array.isArray(report.followup_alerted) && raw !== null
    && report.followup_alerted.length === raw.length;
  const lines = [];
  (raw === null ? [UNEXPECTED] : raw).forEach((line, i) => {
    const text = raw === null ? line : String(line);
    if (!text) return;
    lines.push({ text, alerted: alertedOk && report.followup_alerted[i] === true });
  });
  // This backend can't send orders (nothing_sent: the reason): no order or cancel left it.
  // It wins over fully_flat and the follow-up, so the banner never says flat or partial.
  if (nothingSent(report)) {
    const why = typeof report.nothing_sent === "string" ? report.nothing_sent.trim().replace(/\.+$/, "") : "";
    return { tone: "error", lines, note: null,
      headline: `⚠ Nothing was sent to Alpaca${why ? `: ${why}` : ""}. Positions may still be open. Check them at Alpaca directly.` };
  }
  const flat = report.fully_flat === true;
  let tone = "ok";
  let headline = "✓ Zero exposure — fully flat.";
  if (lines.length) {
    tone = "warn";
    headline = flat
      ? "⚠ After the kill, still being checked:"
      : "⚠ Not flat. After the kill, still being checked:";
  } else if (!flat) {
    tone = "warn";
    headline = "⚠ Partial: exposure remains.";
  }
  let note = null;
  if (lines.length) {
    note = report.followup_recheck === true
      ? "A line may clear as the flatten fills; the server re-checks about a minute later and alerts what is still unresolved."
      : "A line may clear as the flatten fills. Check Alerts and the Journal, and the broker's positions and orders if in doubt.";
  }
  return { tone, headline, lines, note };
}

// The flatten part of the banner: its error when it failed, else its detail.
export function flattenText(flatten) {
  if (!flatten?.attempted) return null;
  if (flatten.ok === false && flatten.error) return flatten.error;
  return flatten.detail || flatten.error || null;
}
