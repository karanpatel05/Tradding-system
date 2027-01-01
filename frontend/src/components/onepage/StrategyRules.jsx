// "Rules" on a strategy's card, read when it is opened: the list doesn't carry them.
import { useState } from "react";
import { api } from "../../api.js";

export function RuleList({ ov }) {
  return (
    <dl className="op-rules">
      {[["Entry", ov.entry_logic], ["Exit", ov.exit_logic], ["Selection", ov.selection_criteria]].filter(([, t]) => t)
        .map(([name, t]) => <div key={name}><dt>{name}</dt><dd>{t}</dd></div>)}
      {ov.rules?.length > 0 && <div><dt>All rules</dt><dd><ul>{ov.rules.map((r) => <li key={r}>{r}</li>)}</ul></dd></div>}
    </dl>
  );
}

export default function StrategyRules({ keyName, name }) {
  const [state, setState] = useState({});
  const load = () => {
    setState({ busy: true });
    api.strategy(keyName).then((d) => setState({ ov: d.overview }), () => setState({ error: true }));
  };
  return (
    <details className="op-rules-box" onToggle={(e) => { if (e.currentTarget.open && !state.ov && !state.busy) load(); }}>
      <summary aria-label={`Rules of ${name}`}>Rules</summary>
      {state.ov ? <RuleList ov={state.ov} /> : <p className="op-sub">{state.error ? "The rules couldn't be loaded. Close and open this again." : "Loading…"}</p>}
    </details>
  );
}
