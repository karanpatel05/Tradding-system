// Pure helpers for the strategy comparison (the backtests on Strategies). Every statistic
// comes from the server; here they are only filtered, sorted and formatted. Values are
// rounded for display and nowhere else.
export const ALL = "All";

export const COLUMNS = [
  { key: "name", label: "Strategy", text: true },
  { key: "days", label: "Days" },
  { key: "total", label: "Total P&L" },
  { key: "win_pct", label: "Win %" },
  { key: "win_streak", label: "Win streak" },
  { key: "loss_streak", label: "Loss streak" },
  { key: "avg_day", label: "Avg/day" },
  { key: "worst_day", label: "Worst day" },
  { key: "max_drawdown", label: "Max drawdown" },
  { key: "return_drawdown", label: "Return/drawdown" },
  { key: "sharpe", label: "Sharpe" },
  { key: "fills", label: "Fills", text: true },
];
const DATE_COLUMN = { key: "checked_through", label: "Data through", text: true };

// The scorecard's columns. Each strategy's own date is shown once the published file has
// them (freshness.js).
export const columnsFor = (strategies) =>
  (strategies.some((s) => s.checked_through) ? [...COLUMNS.slice(0, -1), DATE_COLUMN, COLUMNS.at(-1)] : COLUMNS);

const finite = (v) => typeof v === "number" && Number.isFinite(v);
const grouped = (digits) => new Intl.NumberFormat("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
const whole = grouped(0);
const cents = grouped(2);

// "$1,234" / "−$1,234"; a value that rounds to zero has no sign.
function dollars(v, format) {
  if (!finite(v)) return "—";
  const text = format.format(Math.abs(v));
  return (v < 0 && /[1-9]/.test(text) ? "−$" : "$") + text;
}
export const money = (v) => dollars(v, whole);
export const moneyCents = (v) => dollars(v, cents);
// "+$12.50" / "−$8.00"; a day at $0 has no sign.
export const moneySigned = (v) => (finite(v) && cents.format(Math.abs(v)) !== "0.00" && v > 0 ? "+" : "") + dollars(v, cents);
export const totalSigned = (v) => (finite(v) && v > 0 && whole.format(v) !== "0" ? "+" : "") + money(v);
export const percent = (v) => (finite(v) ? v.toFixed(1) + "%" : "—");
export const ratio = (v) => (finite(v) ? v.toFixed(2).replace("-", "−") : "—");
export const count = (v) => (finite(v) ? whole.format(v) : "—");
export const tone = (v) => (!finite(v) || v === 0 ? "" : v > 0 ? "pos" : "neg");

const utc = (options) => new Intl.DateTimeFormat("en-US", { timeZone: "UTC", ...options });
const dayText = utc({ month: "short", day: "numeric", year: "numeric" });
const weekdayText = utc({ weekday: "short", month: "short", day: "numeric", year: "numeric" });
const monthText = utc({ month: "short", year: "numeric" });
const publishedText = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", month: "short", day: "numeric", year: "numeric",
  hour: "numeric", minute: "2-digit", timeZoneName: "short",
});
const safe = (format, date) => (Number.isNaN(date.getTime()) ? "—" : format.format(date));
export const formatDay = (iso) => safe(dayText, new Date(iso + "T12:00:00Z"));
export const formatWeekday = (iso) => safe(weekdayText, new Date(iso + "T12:00:00Z"));
export const formatMonth = (ym) => safe(monthText, new Date(ym + "-15T12:00:00Z"));
export const formatPublished = (iso) => safe(publishedText, new Date(iso));

// The strategies and added-up totals for one underlying, or for all of them.
export function filterComparison(data, underlying) {
  const strategies = (data?.strategies || []).filter((s) => underlying === ALL || s.underlying === underlying);
  const group = data?.groups?.[underlying] || null;
  return {
    strategies,
    group,
    months: Object.keys(group?.months || {}).sort(),
    years: Object.keys(group?.years || {}).sort(),
  };
}

const OWN = new Set(["name", "fills", "checked_through"]);
const cell = (s, key) => (OWN.has(key) ? s[key] : s.stats[key]);

// Sorted copy for the scorecard. A missing figure goes last in either direction, and
// equal ones keep the published order.
export function sortStrategies(strategies, key, direction) {
  const sign = direction === "ascending" ? 1 : -1;
  return [...strategies].sort((a, b) => {
    const x = cell(a, key);
    const y = cell(b, key);
    if (x == null || y == null) return x == null && y == null ? 0 : x == null ? 1 : -1;
    return sign * (typeof x === "string" ? x.localeCompare(y) : x - y);
  });
}

// The next sort after a header is pressed: the same column turns around; a new one starts
// with the largest number, or A to Z.
export function nextSort(current, key) {
  if (current.key === key) return { key, direction: current.direction === "ascending" ? "descending" : "ascending" };
  return { key, direction: [...COLUMNS, DATE_COLUMN].find((c) => c.key === key)?.text ? "ascending" : "descending" };
}

// A name as one or two lines for a narrow chart. Never cut short: "$1" and "$2" at the end
// are what tells two strategies apart.
export function twoLines(name, limit) {
  if (name.length <= limit) return [name];
  const cut = name.lastIndexOf(" ", limit);
  return cut > 0 ? [name.slice(0, cut), name.slice(cut + 1)] : [name];
}

// Bars, highest first. A strategy with no drawdown has no ratio, so no bar.
export function ratioRows(strategies) {
  const known = strategies.filter((s) => finite(s.stats.return_drawdown));
  return sortStrategies(known, "return_drawdown", "descending").map((s) => ({
    name: s.name, value: s.stats.return_drawdown, total: s.stats.total,
    drawdown: s.stats.max_drawdown, flag: s.flag,
  }));
}

const noon = (date) => Date.parse(date + "T12:00:00Z");
export const equityRows = (equity) =>
  (equity?.dates || []).map((date, i) => ({ t: noon(date), date, value: equity.values[i] }));

// One time range and one set of year marks for every small chart, so they line up.
export function timeAxis(strategies) {
  const ends = strategies.flatMap((s) => (s.equity.dates.length ? [s.equity.dates[0], s.equity.dates.at(-1)] : [])).sort();
  if (!ends.length) return { domain: [0, 1], ticks: [] };
  const ticks = [];
  for (let y = Number(ends[0].slice(0, 4)) + 1; y <= Number(ends.at(-1).slice(0, 4)); y += 1) ticks.push(noon(y + "-01-01"));
  return { domain: [noon(ends[0]), noon(ends.at(-1))], ticks };
}

// Round-number marks for a dollar axis that always holds $0: three to five steps of
// 1, 2, 2.5 or 5 times a power of ten.
export function moneyAxis(values) {
  const low = Math.min(0, ...values);
  const high = Math.max(0, ...values);
  if (high === low) return { domain: [0, 1], ticks: [0] };
  const rough = (high - low) / 3.5;
  const power = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 2.5, 5, 10].map((n) => n * power).find((n) => n >= rough);
  const ticks = [];
  for (let n = Math.floor(low / step); n <= Math.ceil(high / step); n += 1) ticks.push(n * step);
  return { domain: [ticks[0], ticks.at(-1)], ticks };
}

// How strongly to shade a cell: 8 to 45 %, against the largest value in its own row or
// column, so a small strategy's months can still be read.
export function shade(value, values) {
  if (!finite(value) || value === 0) return 0;
  const top = Math.max(...values.filter(finite).map(Math.abs));
  return Math.round(8 + 37 * (Math.abs(value) / top));
}
