// Overview's System health card: one row per signal, each linking to where it is set up.
const DOT = { ok: "on", idle: "", warn: "warn", bad: "bad" };

export default function SystemHealth({ rows, onOpen }) {
  return (
    <section className="card overview-health" aria-label="System health">
      <h2>System health</h2>
      <ul>
        {rows.map((r) => (
          <li key={r.key}>
            <span><span className={`dot ${DOT[r.tone]}`} aria-hidden="true" />{r.label}</span>
            <span className={r.tone === "warn" || r.tone === "bad" ? "amber" : "muted"}>
              {r.text}
              {r.link && onOpen && <> · <button className="strat-inline-link" onClick={() => onOpen(r.link)}>Open</button></>}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}
