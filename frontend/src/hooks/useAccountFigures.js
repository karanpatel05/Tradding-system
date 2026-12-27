// Account-level figures shared by Home and Positions: the strategy directory, the live
// positions poll and today's / this month's / this year's P&L across strategies.
import { useStrategies } from "./useStrategies.js";
import { useLiveStrategyPositions } from "../components/LiveStrategyPositions.jsx";
import { todayOf } from "../components/StrategyCard.jsx";
import { accountPeriods, fundTotals, listedStrategies, provisionalPart, sumKnown } from "../components/strategyData.js";
import { sumUnpriced, unpricedCount } from "../components/unpriced.js";

export function useAccountFigures() {
  const directory = useStrategies({ refreshMs: 30000 });
  const listed = listedStrategies(directory.data?.strategies || []);
  const cards = listed.filter((s) => s.ready && !s.archived);
  const live = useLiveStrategyPositions(cards.some((s) => !s.external_runner), directory.data?.session_date);
  const liveRow = (key) => (live.error ? undefined : live.snapshot?.strategies?.[key]);
  const todays = cards.map((s) => todayOf(s, liveRow(s.key), Boolean(live.error)));
  const todayTotal = sumKnown(todays.map((t) => t.value));
  return {
    directory,
    listed,
    cards,
    live,
    todays,
    funds: fundTotals(listed),
    today: {
      value: todayTotal,
      // Strategies without a figure are left out of the total; say so rather than hide it.
      missing: todayTotal == null ? 0
        : todays.filter((t, i) => t.value == null && !unpricedCount(liveRow(cards[i].key))).length,
      unpriced: sumUnpriced(cards.map((s) => liveRow(s.key))),
      provisional: provisionalPart(todays),
      live: todays.some((t) => t.live),
    },
    periods: directory.data ? accountPeriods(listed) : null,
  };
}
