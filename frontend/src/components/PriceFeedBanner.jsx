// Live prices are missing, and since when. Prices only: positions, orders and the strategies'
// switches come from other requests and go on as usual.
import { useEffect, useState } from "react";
import { pricesDownSince, subscribeFeed } from "../hooks/marketTicks.js";

export const downText = (since) => `Live prices are down since ${new Date(since).toLocaleString("en-US", {
  timeZone: "America/New_York", hour: "2-digit", minute: "2-digit", hourCycle: "h23" })} ET. The app keeps trying.`;

export default function PriceFeedBanner() {
  const [since, setSince] = useState(pricesDownSince);
  useEffect(() => {
    setSince(pricesDownSince());
    return subscribeFeed(setSince);
  }, []);
  return since ? <div className="reconnect-banner" role="status">{downText(since)}</div> : null;
}
