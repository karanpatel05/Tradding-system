// Lines in the server's settings file that it can't use, in plain words, from
// GET /api/system/status: `settings_problems` ({setting, line, used, text, blocks}; null for
// what doesn't apply). The server decides what each one blocks. Names only, never a value.

const sides = (blocks) => (Array.isArray(blocks) ? blocks : []).filter((b) => typeof b === "string" && b);
// "QQQ", or "QQQ or XSP".
export const either = (blocks) => sides(blocks).join(" or ");
const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);

// What the app does without the line, to follow "…can't be used". New wording from the
// server is shown as it came.
function instead(used) {
  if (!used) return "";
  if (used === "default used") return ", so the app uses its default";
  if (used === "defaults used") return ", so the app uses its defaults for them";
  if (used === "line ignored") return ", so the app ignores the line";
  if (/^treated as /.test(used)) return `, so it's ${used}`;
  return ` (${used})`;
}

export function problemText(problem) {
  if (!problem || typeof problem !== "object") return null;
  const { setting, line, used, text } = problem;
  const blocks = sides(problem.blocks);
  const effect = blocks.length ? `No new ${either(blocks)} trades.` : "It doesn't block trading.";
  if (setting) {
    // A cap that blocks nothing has been replaced by the one saved on the dashboard.
    if (used === "treated as 0" && !blocks.length) return `${setting} can't be used. The cap saved on the dashboard is used.`;
    return `${setting} can't be used${instead(used)}. ${effect}`;
  }
  if (typeof text === "string" && text) return `${capital(text)}${instead(used)}. ${effect}`;
  if (line != null) return `Line ${line} of the settings file can't be read${instead(used)}. ${effect}`;
  return `A line in the settings file can't be used. ${effect}`;
}

// Whether Kill can act is the server's `trader`, never a guess: a bad key line, for one, blocks
// both strategies and also leaves this service unable to send anything. Unknown says nothing.
function killNote(trader) {
  if (trader === true) return " Kill, closes and stops still work.";
  if (trader === false) return " Kill can't send orders from here right now: if anything is open, close it in Alpaca's own app.";
  return "";
}

// The System health row, or null when there is nothing to say.
export function settingsRow(status) {
  const problems = Array.isArray(status?.settings_problems) ? status.settings_problems : [];
  const lines = problems.map(problemText).filter(Boolean);
  if (!lines.length) return null;
  const blocking = problems.some((p) => sides(p?.blocks).length > 0);
  return {
    key: "settings", label: "Settings", tone: "warn",
    text: lines.length === 1 ? "1 problem" : `${lines.length} problems`,
    lines,
    fix: `Fix ${lines.length === 1 && !problems.some((p) => p?.text) ? "the line" : "these lines"} in the settings file, then restart through SYSTEM MAINTAINENCE.${blocking ? killNote(status.trader) : ""}`,
  };
}

// The Trading row when bad settings alone block new trades: short, because the Settings row
// has the detail. Null for any other reason, which is then shown in full.
export function blockedBySettings(status) {
  const by = either(status?.entries_blocked_by_settings);
  return by && settingsRow(status)
    ? `New ${by.replace(" or ", " and ")} trades blocked by ${status.settings_problems.length === 1 ? "a settings problem" : "settings problems"} (see Settings)` : null;
}
