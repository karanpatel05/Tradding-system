// The Allocation tab's position preview, mirroring the server's sizing (#190,
// fund_allocation.position_for, then the live cap):
// - fund rounded to cents; 0 or less sizes 0;
// - a positive fund below one unit sizes 1 (the minimum rule);
// - otherwise floor(fund / unit);
// - then never more than the live cap, when there is one.
// QQQ's minimum-rule spread trades only if the fund covers one spread's max loss (checked
// at the worst credit; the threshold depends on width and fees, so it isn't hard-coded).
// Fund to the cent. Close to the server's Python round(equity * pct / 100, 2), which
// rounds exact half-cents to even: the two can differ by a cent on such values only.
export const fundFor = (equity, percent) => Math.round(equity * percent) / 100;

export function minRuleApplies(fund, perUnit) {
  const f = Math.round(fund * 100) / 100;
  return f > 0 && f < perUnit;
}

export function positionFor(fund, perUnit) {
  const f = Math.round(fund * 100) / 100;
  if (!(f > 0) || !(perUnit > 0)) return 0;
  if (f < perUnit) return 1;
  return Math.floor(f / perUnit + 1e-9);
}

// {units, minRule, capped}: the position after the live cap (cap null/undefined = none).
export function sizedPosition(fund, perUnit, cap) {
  const raw = positionFor(fund, perUnit);
  const hasCap = Number.isInteger(cap) && cap >= 0;
  const units = hasCap ? Math.min(raw, cap) : raw;
  return { units, minRule: minRuleApplies(fund, perUnit) && units > 0, capped: hasCap && units < raw };
}
