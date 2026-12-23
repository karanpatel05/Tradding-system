// What the kill switch's reply means, for the banner under Emergency stop.
// "Fully flat" only when the broker reports zero exposure AND the follow-up (#189, K1)
// found nothing left to resolve. A follow-up line means something still needs a look,
// whatever fully_flat says. The follow-up's second pass (about a minute later) is not in
// the reply: it goes to the journal and alerts.
export function killSummary(report) {
  if (!report) return null;
  if (report.error) return { tone: "error", headline: `Kill failed: ${report.error}`, lines: [], recheck: false };
  const hasFollowup = Array.isArray(report.followup);
  const followup = hasFollowup ? report.followup.map(String).filter(Boolean) : [];
  const flat = report.fully_flat === true;
  let tone = "ok";
  let headline = "✓ Zero exposure — fully flat.";
  if (followup.length) {
    tone = "warn";
    headline = flat
      ? "⚠ Broker shows flat, but the follow-up found something to resolve:"
      : "⚠ Not fully flat. The follow-up found:";
  } else if (!flat) {
    tone = "warn";
    headline = "⚠ Partial: not fully flat.";
  }
  return { tone, headline, lines: followup, recheck: hasFollowup };
}
