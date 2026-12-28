// Option contracts in the words used for closing them at Alpaca: sold or bought, how many,
// strike, put or call, expiry. Pure. Used wherever a held trade is shown, so two QQQ trades
// on one day can't be mixed up.
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

export function parseContract(symbol) {
  const m = /^([A-Z]+)\s*(\d{2})(\d{2})(\d{2})([CP])(\d{8})$/.exec(String(symbol || ""));
  if (!m) return null;
  const [, root, yy, mm, dd, right, strike] = m;
  if (!MONTHS[Number(mm) - 1]) return null;
  return { root, strike: Number(strike) / 1000, right: right === "C" ? "call" : "put",
    expiry: `${MONTHS[Number(mm) - 1]} ${Number(dd)}, 20${yy}`, symbol: String(symbol).replace(/\s+/g, "") };
}

export const contractName = (c) => `${c.root} ${c.strike} ${c.right}`;
// Options are sold or bought; shares stay short or long.
export const sideWord = (leg) => (parseContract(leg.symbol) ? (leg.side === "short" ? "Sold" : "Bought") : leg.side === "short" ? "Short" : "Long");

export const NOT_KNOWN = "The app can't tell right now what this strategy holds. Check Alpaca.";

// What a strategy holds, for its card: {lines: [{side, quantity, name, expiry, symbol}]},
// {unknown: true}, {loading: true}, or null when it surely holds nothing. `openLegs` is the
// strategy list's own count: an empty answer that contradicts it is unknown, never "nothing".
export function heldContracts({ openLegs, row, loading = false }) {
  const legs = row?.positions;
  if (Array.isArray(legs) && legs.length) {
    // The sold option first: it is the one that must never be left alone.
    const sold = (l) => (l.side === "short" ? 0 : 1);
    return { lines: [...legs].sort((a, b) => sold(a) - sold(b)).map((leg) => {
      const c = parseContract(leg.symbol);
      return { side: sideWord(leg), quantity: leg.quantity ?? "?", name: c ? contractName(c) : String(leg.symbol), expiry: c?.expiry || null, symbol: c?.symbol || String(leg.symbol) };
    }) };
  }
  if (openLegs === 0 && (legs === undefined || Array.isArray(legs))) return null;
  return loading ? { loading: true } : { unknown: true };
}
