// "Pause all strategies" on the broken-dashboard screen: the existing pause, one request per
// strategy that is on, and what came of each. Pure, apart from the two calls it is given.
// "exiting" doesn't say whether a trade is open or an order is still on its way.
const ON_ITS_WAY = "an order on its way can still fill, and an open trade is still managed";
const isOn = (s) => Boolean(s?.controls?.running ?? s?.running);
const finishing = (s) => s?.controls?.state === "managing_exits" || s?.status === "exiting";

// {rows: [{key, name, ok, text}]}, one row per strategy, or {error} when the list can't be
// read, so nothing was paused. One failure never stops the others.
export async function pauseAll({ list, stop }) {
  let strategies;
  try {
    strategies = (await list())?.strategies;
    if (!Array.isArray(strategies)) throw new Error("the server's answer has no strategies");
  } catch (e) {
    return { error: `Nothing was paused: the list of strategies can't be read (${e?.message || e}).` };
  }
  const listed = strategies.filter((s) => s?.key && s.ready && !s.archived && !s.external_runner);
  const rows = await Promise.all(listed.map(async (s) => {
    const row = { key: s.key, name: s.name || s.key };
    if (finishing(s)) return { ...row, ok: true, text: `already paused; ${ON_ITS_WAY}` };
    if (!isOn(s)) return { ...row, ok: true, text: "was already off" };
    try {
      const result = await stop(s.key);
      if (result?.note) return { ...row, ok: false, text: `paused, but ${result.note}` };
      return { ...row, ok: true, text: result?.status === "exiting" ? `paused; ${ON_ITS_WAY}` : "paused" };
    } catch (e) {
      return { ...row, ok: false, text: `NOT confirmed as paused: ${e?.message || e}` };
    }
  }));
  return { rows };
}
