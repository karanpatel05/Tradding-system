// The estimated-IBKR-fee cards. The server sends the figures (`ibkr_fees`); this only
// picks the cards to show and words them. It is not a broker setting.
import { ALL, formatDay, money, moneyCents } from "./comparisonData.js";

export const CASES = [
  { key: "alpaca", label: "Alpaca" },
  { key: "ibkr_low", label: "IBKR lowest" },
  { key: "ibkr_high", label: "IBKR highest" },
];

// What each card has to explain, by strategy key. Only these two get a card: any other key
// would show figures without their caveat.
const CARDS = {
  qqq_credit_spread: {
    name: "QQQ credit spread",
    underlying: "QQQ",
    notes: [
      "This is a separate backtest from the scorecard's first-hour spread $1, which has no fees, starts earlier and prices some entries differently.",
      "Doesn't include days when IBKR closes the spread early.",
    ],
  },
  xsp_iron_fly: {
    name: "XSP iron fly",
    underlying: "XSP",
    notes: ["The Alpaca total uses one fee per leg, measured on the app's own paper trades. The scorecard uses a lower estimate."],
  },
};

const text = (v) => (typeof v === "string" && v.trim() ? v : null);

// The cards for the chosen underlying; none when the server sent no fee figures. A
// malformed entry is skipped: an error here would blank the whole app, Kill included.
export function feeCards(data, underlying) {
  const { strategies, rates_as_of: ratesAsOf } = data?.ibkr_fees || {};
  if (!Array.isArray(strategies)) return [];
  const range = "The IBKR range depends on which exchange fills the order.";
  const first = text(ratesAsOf) ? `${range} IBKR rates as of ${formatDay(ratesAsOf)}.` : range;
  return Object.entries(CARDS)
    .filter(([, card]) => underlying === ALL || card.underlying === underlying)
    .flatMap(([key, card]) => {
      const s = strategies.find((x) => x?.key === key);
      const cases = Array.isArray(s?.cases) ? s.cases.filter((c) => CASES.some((k) => k.key === c?.key)) : [];
      if (!cases.length) return [];
      return [{
        key, name: text(s.name) || card.name, days: s.days, from: s.from, to: s.to,
        rows: feeRows(cases, s.year), notes: [first, ...card.notes],
      }];
    });
}

// A figure with the wrong sign is shown as unknown, not as a rebate or a gain: a fee is
// zero or more, a drawdown zero or less, both in dollars for one contract.
const fee = (v) => (v >= 0 ? v : null);
const drawdown = (v) => (v <= 0 ? v : null);
const asSent = (v) => v;

function feeRows(cases, year) {
  const row = (label, field, show, check, toned) => ({
    label, show, toned, values: CASES.map((c) => check(cases.find((x) => x.key === c.key)?.[field])),
  });
  return [
    row("Fee a day", "fee_per_day", moneyCents, fee, false),
    row("Total P&L", "total", money, asSent, true),
    row(`${Number.isInteger(year) ? year : "Latest year"} P&L`, "this_year", money, asSent, true),
    row("Max drawdown", "max_drawdown", money, drawdown, false),
  ];
}
