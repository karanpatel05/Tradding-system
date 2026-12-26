// What the QQQ and XSP backtests would have made with IBKR's fees. Display only.
import { count, formatDay, tone } from "./comparisonData.js";
import { CASES, feeCards } from "./ibkrFees.js";

function FeeCard({ card }) {
  const id = "cmp-fees-" + card.key;
  return (
    <section className="card" aria-labelledby={id}>
      <h2 id={id}>{card.name}: Alpaca and IBKR fees</h2>
      <p className="cmp-sub">
        Backtest, estimated IBKR fees. One contract a day, {count(card.days)} days, {formatDay(card.from)} to {formatDay(card.to)}.
      </p>
      <div className="table-scroll">
        <table className="table cmp-table cmp-fees">
          <thead>
            <tr><th scope="col" className="txt">Per contract</th>{CASES.map((c) => <th key={c.key} scope="col">{c.label}</th>)}</tr>
          </thead>
          <tbody>
            {card.rows.map((r) => (
              <tr key={r.label}>
                <th scope="row" className="txt">{r.label}</th>
                {CASES.map((c, i) => <td key={c.key} className={r.toned ? tone(r.values[i]) : undefined}>{r.show(r.values[i])}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <ul className="cmp-fee-notes">
        <li>The IBKR range depends on which exchange fills the order.</li>
        {card.notes.map((n) => <li key={n}>{n}</li>)}
      </ul>
    </section>
  );
}

export default function IbkrFees({ data, underlying }) {
  const cards = feeCards(data, underlying);
  if (!cards.length) return null;
  return <div className="cmp-pair">{cards.map((c) => <FeeCard key={c.key} card={c} />)}</div>;
}
