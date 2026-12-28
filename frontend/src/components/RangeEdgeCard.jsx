// A display-only card for the QQQ range-edge spread, which isn't built yet (ADR-0032). It
// has no server data and can't send anything: the switch is always off and disabled. It
// gives way to the real strategy as soon as the server lists it; delete this file then.
import "./strategies.css";
import "./strategies-redesign.css";

export const RANGE_EDGE_KEY = "qqq_range_edge";

// Only when the server's list has arrived and doesn't name the strategy. With no list we
// can't know, so a card that says "not trading" would be a guess.
export const showRangeEdgeCard = (data) =>
  Array.isArray(data?.strategies) && !data.strategies.some((s) => s?.key === RANGE_EDGE_KEY);

export default function RangeEdgeCard({ onOpenBacktests }) {
  return (
    <article className="card sr-card" aria-labelledby="range-edge-name">
      <div className="sr-card-head">
        <div>
          <h3 className="strat-name" id="range-edge-name">QQQ range-edge spread $1</h3>
          <div className="strat-sub">Options · QQQ</div>
        </div>
        <div className="sr-card-state">
          <span className="st-mark idle"><i aria-hidden="true" />Off</span>
          <button type="button" role="switch" aria-checked={false} aria-label="QQQ range-edge spread $1 off"
            aria-describedby="range-edge-why" className="sr-switch" disabled />
        </div>
      </div>
      <p className="sr-desc" id="range-edge-why">
        Not trading. This strategy is still being built and can&apos;t be switched on yet.
      </p>
      <p className="sr-desc">
        The same trade as the QQQ spread, but it sells at the low or high of the first hour.
      </p>
      {onOpenBacktests && (
        <div className="sr-actions">
          <button type="button" className="strat-inline-link" onClick={onOpenBacktests}>Compare it on Backtests</button>
        </div>
      )}
    </article>
  );
}
