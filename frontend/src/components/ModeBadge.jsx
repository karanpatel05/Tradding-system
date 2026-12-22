// The account-mode badge on every screen's toolbar: a red "LIVE — real money" in live
// mode, a neutral "PAPER" otherwise. It also prefixes the browser tab title with "LIVE".
import { useEffect } from "react";
import { useSystemStatus } from "../hooks/useAccountMode.js";
import { accountModeOf, modeBadge, pageTitle } from "./accountMode.js";

export default function ModeBadge() {
  const health = useSystemStatus();
  const mode = accountModeOf(health);
  useEffect(() => {
    document.title = pageTitle(mode);
  }, [mode]);
  const b = modeBadge(health);
  return <span className={`acct-badge ${b.tone}`} role={b.tone === "paper" ? undefined : "status"} title={b.title}>{b.text}</span>;
}
