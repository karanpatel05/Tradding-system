// The contracts a strategy holds, on its card. No prices, so it reads the same without them.
import { NOT_KNOWN, heldContracts } from "./contracts.js";

export default function HeldContracts({ name, openLegs, row, loading, asOf = null }) {
  const held = heldContracts({ openLegs, row, loading, stale: Boolean(asOf) });
  if (!held) return null;
  if (held.loading) return <p className="sr-desc" role="status">Reading what it holds…</p>;
  if (held.unknown) return <p className="re-warn sr-held-unknown" role="alert">{NOT_KNOWN}</p>;
  return (
    <div className="sr-held">
      <h4>{name} holds now</h4>
      <ul aria-label={`${name} holds`}>
        {held.lines.map((l) => (
          <li key={`${l.side}${l.symbol}`}>
            <b>{l.side} {l.quantity}</b> {l.name}{l.expiry && <span>, expires {l.expiry}</span>}
            <small>{l.symbol}</small>
          </li>
        ))}
      </ul>
      {held.advice && <p className={held.advice.ok ? "sr-held-pair" : "re-warn"}>{held.advice.text}</p>}
      {asOf && <p className="re-warn">This is from {asOf}; the app can&apos;t update it right now. Check Alpaca.</p>}
    </div>
  );
}
