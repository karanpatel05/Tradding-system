// Broker balances for Overview. A failed read can arrive as a normal reply holding an
// empty account and a note, so "has balances" is checked, never assumed.
const usable = (a) => a != null && a.net_liquidation != null && Number.isFinite(Number(a.net_liquidation));

// The /api/account reply as { account, error }: balances, or the reason there are none.
export function accountState(reply) {
  const account = reply?.account && typeof reply.account === "object" ? reply.account : reply;
  if (usable(account)) return { account, error: null };
  return { account: null, error: String(reply?.note || "the broker can't be read right now").replace(/\.+$/, "") };
}

// The live feed's balances when it has any, else the polled ones, else null.
export const pickAccount = (live, polled) => (usable(live) ? live : usable(polled) ? polled : null);
