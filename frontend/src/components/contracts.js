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

// What a strategy holds, for its card: {lines: [{side, quantity, name, expiry, symbol}], advice},
// {unknown: true}, {loading: true}, or null when it surely holds nothing. `openLegs` is the
// strategy list's own count: an empty answer that contradicts it is unknown, never "nothing".
export function heldContracts({ openLegs, row, loading = false, stale = false }) {
  const legs = row?.positions;
  if (Array.isArray(legs) && legs.length) {
    // The sold option first: it is the one that must never be left alone.
    const sold = (l) => (l.side === "short" ? 0 : 1);
    return { lines: [...legs].sort((a, b) => sold(a) - sold(b)).map((leg) => {
      const c = parseContract(leg.symbol);
      return { side: sideWord(leg), quantity: leg.quantity ?? "?", name: c ? contractName(c) : String(leg.symbol), expiry: c?.expiry || null, symbol: c?.symbol || String(leg.symbol) };
    }), advice: closeAdvice({ openLegs, legs, stale }) };
  }
  if (openLegs === 0 && (legs === undefined || Array.isArray(legs))) return null;
  return loading ? { loading: true } : { unknown: true };
}

// The list's count and the live answer are read at different moments; whichever is right,
// a trade they don't agree on is no trade to close by this page.
export const disagree = (openLegs, legs) => Array.isArray(legs) && openLegs !== legs.length;
export function closeAdvice({ openLegs, legs, stale = false }) {
  const advice = pairAdvice(legs);
  if (!advice || stale) return null; // when it is stale, the card says from when it is
  if (disagree(openLegs, legs)) return { ok: false, text: "The app's own records don't agree on this right now. Check Alpaca before you close anything." };
  return advice;
}

// What to do with the options one strategy holds: a complete pair (as many sold as bought,
// same expiry, same kind) is closed as one order. Anything else isn't called a pair.
export function pairAdvice(legs) {
  const options = (legs || []).map((l) => ({ l, c: parseContract(l.symbol) })).filter((x) => x.c);
  if (!options.length) return null;
  const sold = options.filter((x) => x.l.side === "short"), bought = options.filter((x) => x.l.side !== "short");
  const [a, b] = [sold[0], bought[0]];
  if (options.length === 2 && a && b && a.l.quantity > 0 && a.l.quantity === b.l.quantity
    && a.c.expiry === b.c.expiry && a.c.right === b.c.right && a.c.root === b.c.root) return { ok: true, text: "If Alpaca still shows both, close these two as one order." };
  return { ok: false, text: sold.length ? "This isn't a complete pair: a sold option may be without its protection. Check Alpaca."
    : "This isn't a complete pair: only bought options are held. Check Alpaca." };
}
