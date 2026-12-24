// "A newer version is available — Reload": shown when the server now serves a different
// build than this tab is running (after a restart with new code). Checks every few
// minutes and when the tab comes back into view; never reloads by itself.
import { useEffect, useState } from "react";
import { currentEntry, entryFromHtml, isStale } from "../buildCheck.js";

const CHECK_MS = 3 * 60 * 1000;

export default function StaleBuildBanner() {
  const [stale, setStale] = useState(false);
  useEffect(() => {
    const current = currentEntry();
    if (!current) return undefined; // the dev server, or not a built page
    let alive = true;
    const check = async () => {
      if (document.visibilityState === "hidden") return;
      try {
        const res = await fetch("/", { cache: "no-store", credentials: "same-origin" });
        if (!res.ok) return;
        const served = entryFromHtml(await res.text());
        if (alive && isStale(current, served)) setStale(true);
      } catch {
        // Offline or restarting: try again next time.
      }
    };
    const timer = setInterval(check, CHECK_MS);
    document.addEventListener("visibilitychange", check);
    return () => {
      alive = false;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", check);
    };
  }, []);
  if (!stale) return null;
  return (
    <p className="banner warn stale-build" role="status">
      A newer version of the dashboard is available.{" "}
      <button className="btn tiny" onClick={() => window.location.reload()}>Reload</button>
    </p>
  );
}
