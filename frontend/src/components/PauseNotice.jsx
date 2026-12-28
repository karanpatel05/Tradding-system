// The answer to a pause, on the strategy's own card and Details page.
import { useSyncExternalStore } from "react";
import { closeNotice, readNotices, subscribeNotices } from "./pauseNotice.js";

export default function PauseNotice({ keyName }) {
  const n = useSyncExternalStore(subscribeNotices, readNotices, readNotices)[keyName];
  if (!n || n.closed) return null;
  return (
    <div className={`banner ${n.tone} pause-notice`} role={n.tone === "ok" ? "status" : "alert"}>
      <span>{n.text}</span>
      <button type="button" className="btn ghost tiny" onClick={() => closeNotice(keyName)}>Close</button>
    </div>
  );
}
