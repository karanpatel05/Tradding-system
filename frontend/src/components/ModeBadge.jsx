// The account-mode badge on every screen's toolbar: a red "LIVE — real money" in live
// mode, a neutral "PAPER" otherwise. It also prefixes the browser tab title with "LIVE".
import { useEffect } from "react";
import { useAccountMode } from "../hooks/useAccountMode.js";
import { isLive, pageTitle } from "./accountMode.js";

export default function ModeBadge() {
  const mode = useAccountMode();
  useEffect(() => {
    document.title = pageTitle(mode);
  }, [mode]);
  return isLive(mode)
    ? <span className="acct-badge live" role="status" title="Orders go to the live Alpaca account">LIVE — real money</span>
    : <span className="acct-badge paper" title="Orders go to the Alpaca paper account">PAPER</span>;
}
