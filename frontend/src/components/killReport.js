// What the kill switch's reply means, for the banner under Emergency stop.
// "Fully flat" only when the broker reports zero exposure AND the follow-up (#189, K1)
// found nothing left to resolve. A follow-up line means something still needs a look,
// whatever fully_flat says. The follow-up's second pass (about a minute later) is not in
// the reply: it goes to the journal and alerts.
export function killSummary(report) {
  if (!report) return null;
  if (report.error) return { tone: "error", headline: `Kill failed: ${report.error}`, lines: [], note: null };
  const hasFollowup = Array.isArray(report.followup);
  const followup = hasFollowup ? report.followup.map(String).filter(Boolean) : [];
  const flat = report.fully_flat === true;
  let tone = "ok";
  let headline = "✓ Zero exposure — fully flat.";
  if (followup.length) {
    tone = "warn";
    headline = flat
      ? "⚠ After the kill, still being checked:"
      : "⚠ Not fully flat. After the kill, still being checked:";
  } else if (!flat) {
    tone = "warn";
    headline = "⚠ Partial: not fully flat.";
  }
  // Shown with follow-up lines: a "still holds" line alone may just be the flatten
  // still filling; the second pass re-checks it, and urgent items are alerted.
  const note = followup.length
    ? "A \"still holds\" line on its own may mean the flatten is still filling; it is re-checked about a minute later, and urgent items are also alerted."
    : null;
  // Each line as-is; anything but "still holds" (the flatten may still be filling) has
  // already been alerted by the server, since an order may still be live.
  const lines = followup.map((text) => ({ text, alerted: !/still holds/i.test(text) }));
  return { tone, headline, lines, note };
}
