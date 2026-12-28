// "Pause all strategies" on the broken-dashboard screen: the existing pause, one request per
// strategy that is on, and what came of each. Pure, apart from the two calls it is given.
import { pauseAnswer, pauseFailed, within } from "./pauseNotice.js";
import { ON_ITS_WAY, isPausing } from "./strategySwitch.js";

// On, or saved as on: after a restart it may only be waiting to start (main.py resumes both).
const isOn = (s) => Boolean(s?.controls?.running ?? s?.running) || s?.status === "scanning" || s?.status === "active";

// {rows: [{key, name, ok, text}]}, one row per strategy, or {error} when the list can't be
// read, so nothing was paused. One failure never stops the others.
export async function pauseAll({ list, stop }) {
  let strategies;
  try {
    strategies = (await within(list()))?.strategies;
    if (!Array.isArray(strategies)) throw new Error("the server's answer has no strategies");
  } catch (e) {
    return { error: `Nothing was paused: the list of strategies can't be read (${e?.message || e}).` };
  }
  const listed = strategies.filter((s) => s?.key && s.ready && !s.archived && !s.external_runner);
  const rows = await Promise.all(listed.map(async (s) => {
    const row = { key: s.key, name: s.name || s.key };
    if (isPausing(s)) return { ...row, ok: true, text: `Already paused. ${ON_ITS_WAY.charAt(0).toUpperCase()}${ON_ITS_WAY.slice(1)}.` };
    if (!isOn(s)) return { ...row, ok: true, text: "Was already off." };
    try {
      const said = pauseAnswer(await within(stop(s.key)));
      return { ...row, ok: said.tone === "ok", text: said.text };
    } catch (e) {
      return { ...row, ok: false, text: pauseFailed(e).text };
    }
  }));
  return { rows };
}
