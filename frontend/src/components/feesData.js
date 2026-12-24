// Fees on screen (the user's request, 12-24): every net figure already has fees taken
// out; these helpers show the amount. Rule (BACKEND's contract): gross − fees = net to
// the cent, with net the existing figure; fees are "(est.)" until the next-day true-up
// to Alpaca's actual fees, then actual. Unknown is null and shows nothing, never $0.

const cents = (n) => Math.round(n * 100) / 100;

// The fees label: "$0.16 (est.)" or "$0.16".
export function feesText(fees, status) {
  if (!Number.isFinite(fees)) return null;
  const amount = "$" + Math.abs(fees).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return status === "actual" ? amount : `${amount} (est.)`;
}

// {gross, fees, net, status, toClose} for one live-positions strategy row, or null when
// the server sends no fees. Gross is always the existing net + fees, so the line can
// never show figures that don't add up (the server's gross_realized is the same by
// contract; it isn't trusted over the identity).
export function rowFees(row) {
  if (!row || !Number.isFinite(row.fees) || !Number.isFinite(row.realized_pnl)) return null;
  const net = row.realized_pnl;
  const gross = cents(net + row.fees);
  return {
    gross, fees: row.fees, net,
    status: row.fees_status === "actual" ? "actual" : "estimated",
    toClose: Number.isFinite(row.fees_to_close_est) ? row.fees_to_close_est : null,
  };
}

// Account totals for today across strategy rows; null unless every row with a realized
// figure also has fees (a partial total would mislead).
export function totalFees(rows) {
  const list = Object.values(rows || {}).filter((r) => r && Number.isFinite(r.realized_pnl));
  if (!list.length) return null;
  const each = list.map(rowFees);
  if (each.some((f) => f == null)) return null;
  const sum = (k) => cents(each.reduce((a, f) => a + f[k], 0));
  return { gross: sum("gross"), fees: sum("fees"), net: sum("net"),
    status: each.every((f) => f.status === "actual") ? "actual" : "estimated" };
}

// Does gross − fees reconcile with net to the cent?
export const reconciles = (f) => !f || Math.abs(cents(f.gross - f.fees) - f.net) < 0.005;

// Any row in a list carries a fees amount (shows the Fees column only then).
export const anyFees = (rows) => Array.isArray(rows) && rows.some((r) => Number.isFinite(r?.fees));

// "Gross +$1,234.56 · fees $12.34 (est.)" for a period; null when the server sent no fees.
export function periodFeesText(fees, gross, status, signed) {
  if (!Number.isFinite(fees)) return null;
  const g = Number.isFinite(gross) ? `Gross ${signed(gross)} · ` : "";
  return `${g}fees ${feesText(fees, status)}`;
}

// A /sessions row's figures (BACKEND B): the row's own realized_pnl was booked with the
// same-day fee estimate. Once Alpaca's actual has booked, fees_actual and
// realized_pnl_actual (the /pnl figure) are used instead; gross is the same either way.
export function sessionFees(x) {
  if (!x || !Number.isFinite(x.fees)) return null;
  const actual = Number.isFinite(x.fees_actual);
  const fees = actual ? x.fees_actual : x.fees;
  const net = actual && Number.isFinite(x.realized_pnl_actual) ? x.realized_pnl_actual : x.realized_pnl;
  return { fees, net, gross: Number.isFinite(net) ? cents(net + fees) : null, status: actual ? "actual" : "estimated" };
}

// The first finite number among `values` (a field the server may name either way).
export const firstNumber = (...values) => values.find((v) => Number.isFinite(v)) ?? null;
