// The estimated-IBKR-fee cards. The server sends the figures (`ibkr_fees`); this only
// picks the cards to show and words them. It is not a broker setting.
import { ALL, formatDay, money, moneyCents } from "./comparisonData.js";

export const CASES = [
  { key: "alpaca", label: "Alpaca" },
  { key: "ibkr_low", label: "IBKR lowest" },
  { key: "ibkr_high", label: "IBKR highest" },
];

// What each card has to explain, by the start of the strategy's key.
const NOTES = {
  qqq: {
    underlying: "QQQ",
    scorecard: (s) => `The Alpaca total includes Alpaca's fees and starts on ${formatDay(s.from)}. The scorecard's first-hour spread $1 has no fees and starts earlier.`,
    limit: "Doesn't include days when IBKR closes the spread early.",
  },
  xsp: {
    underlying: "XSP",
    scorecard: () => "The Alpaca total uses the fee measured on real fills, $0.61 a leg. The scorecard uses $0.55.",
  },
};
const notesFor = (s) => NOTES[String(s.key).slice(0, 3)];

// The cards for the chosen underlying; none when the server sent no fee figures.
export function feeCards(data, underlying) {
  const strategies = data?.ibkr_fees?.strategies;
  if (!Array.isArray(strategies)) return [];
  return strategies
    .filter((s) => Array.isArray(s.cases) && s.cases.length > 0)
    .filter((s) => underlying === ALL || notesFor(s)?.underlying === underlying)
    .map((s) => ({
      key: s.key, name: s.name, days: s.days, from: s.from, to: s.to, rows: feeRows(s),
      notes: [notesFor(s)?.scorecard(s), notesFor(s)?.limit].filter(Boolean),
    }));
}

function feeRows(s) {
  const row = (label, field, show, toned) => ({
    label, show, toned, values: CASES.map((c) => s.cases.find((x) => x.key === c.key)?.[field]),
  });
  return [
    row("Fee a day", "fee_per_day", moneyCents, false),
    row("Total P&L", "total", money, true),
    row(`${s.year ?? "Latest year"} P&L`, "this_year", money, true),
    row("Max drawdown", "max_drawdown", money, false),
  ];
}
