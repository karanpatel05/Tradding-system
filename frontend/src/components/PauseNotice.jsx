// The answer to a pause, on the strategy's own card and Details page.
import { useEffect, useSyncExternalStore } from "react";
import { closeNotice, dropNotice, pauseIsSaved, readNotices, subscribeNotices } from "./pauseNotice.js";

export default function PauseNotice({ keyName, s }) {
  const n = useSyncExternalStore(subscribeNotices, readNotices, readNotices)[keyName];
  // "Couldn't be saved, press Pause again" is over once the list says it is saved.
  const settled = Boolean(n?.again) && pauseIsSaved(s);
  useEffect(() => { if (settled) dropNotice(keyName); }, [settled, keyName]);
  if (!n || n.closed || settled) return null;
  return (
    <div className={`banner ${n.tone} pause-notice`} role={n.tone === "ok" ? "status" : "alert"}>
      <span>{n.text}</span>
      <button type="button" className="btn ghost tiny" onClick={() => closeNotice(keyName)}>Close</button>
    </div>
  );
}
