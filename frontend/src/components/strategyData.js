// Data logic shared by the Strategies screens. Reads the server's Strategies contract
// (controls, sizing, session, holdings) and falls back to the older flat fields when a
// response predates it, so the screens never need to check strategy names.
import { tradeState } from "./onepage/accountDays.js";
import { sumUnpriced, unpricedCount, unpricedNote } from "./unpriced.js";

const humanize = (s) => (s ? String(s).replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase()) : "—");
const text = (v) => (v === null || v === undefined || v === "" ? "—" : String(v));

const STATUS_CLASS = {
  coming_soon: "soon", managing_exits: "live", archived: "idle", running: "live",
  external: "external", blocked: "blocked", paused: "idle",
};

// One status vocabulary for the list, the selected panel and the detail page.
export function strategyStatus(s) {
  const c = s?.controls;
  if (c) {
    const title = c.state === "external" ? c.blocked_reason || "Runs outside this app"
      : c.state === "archived" || c.state === "blocked" ? c.blocked_reason || undefined : undefined;
    return { label: c.label, cls: STATUS_CLASS[c.state] || "idle", title };
  }
  if (!s.ready) return { label: "Coming soon", cls: "soon" };
  if (s.status === "exiting") return { label: "Managing exits", cls: "live" };
  if (s.archived) return { label: "Archived", cls: "idle", title: s.activation_blocked };
  if (s.running) return { label: "Running", cls: "live" };
  if (s.external_runner) return { label: "External", cls: "external", title: s.activation_blocked || "Runs outside this app" };
  if (s.activation_blocked) return { label: "Blocked", cls: "blocked", title: s.activation_blocked };
  return { label: "Paused", cls: "idle" };
}

// Whether the Start/Pause control applies right now (the server enforces the same).
export function canToggle(s) {
  const c = s?.controls;
  if (c) return Boolean(c.can_start || c.can_pause);
  return s.ready && !s.archived && s.status !== "exiting" && !s.external_runner && (s.running || !s.activation_blocked);
}

// The dollar budget a strategy runs on, or null when it sizes from its own equity.
export function allocationBudget(s) {
  if (s?.sizing) return s.sizing.applies_to_allocated_capital ? s.sizing.budget ?? 0 : null;
  return s?.capital_allocation || 0;
}

// Allocated capital across running strategies: dollar budgets only.
export function allocatedCapital(strategies) {
  return (strategies || [])
    .filter((s) => s.ready && !s.archived && (s.controls ? s.controls.running : s.running))
    .reduce((sum, s) => sum + (allocationBudget(s) || 0), 0);
}

// Minutes after midnight New York time for an ISO timestamp.
export function etMinutes(iso) {
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return null;
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hour: "2-digit", minute: "2-digit", hourCycle: "h23" })
      .formatToParts(new Date(ms))
      .map((p) => [p.type, p.value]),
  );
  return Number(parts.hour) * 60 + Number(parts.minute);
}

// Entry and exit minutes from the server's scheduled events; null when none are given.
export function scheduledMinutes(scheduled) {
  if (!Array.isArray(scheduled) || !scheduled.length) return null;
  const entry = scheduled.find((e) => e.kind === "entry" && !e.skipped);
  // A strategy held to expiry (ADR-0022) has an "expiry" item at the close instead of an exit.
  const exit = scheduled.find((e) => e.kind === "exit") || scheduled.find((e) => e.kind === "expiry");
  // Held to expiry: the server's hold_to_expiry flag on the exit item. Older servers
  // without the flag fall back to the label ("Holds to expiry" / "Hold to expiration").
  const toExpiry = exit && (exit.hold_to_expiry === true
    || (exit.hold_to_expiry === undefined
      && (exit.kind === "expiry" || /\bhold.*expir/i.test(exit.label || ""))));
  return { entry: entry ? etMinutes(entry.at) : null, exit: exit ? etMinutes(exit.at) : null,
    ...(toExpiry ? { exitLabel: "Expiry" } : {}) };
}

const legText = (leg) => `${humanize(leg.side)} ${text(leg.quantity)} ${text(leg.symbol)} @ ${text(leg.entry_price)}`;

// The detail page's Position fact from the full holdings snapshot. The legacy
// ``position`` field (latest open trade only) is used only when no snapshot exists.
export function positionText(detail, empty) {
  const holdings = detail?.holdings;
  const legs = holdings?.positions;
  if (Array.isArray(legs)) {
    if (!legs.length) return empty;
    return legs.length === 1 ? legText(legs[0]) : `${legs.length} open legs`;
  }
  if (holdings?.open_legs > 1) return `${holdings.open_legs} open legs`;
  return detail?.position ? legText(detail.position) : empty;
}

// Whether today's P&L still excludes contracts awaiting their expiration outcome.
export function settlementPending(fromLedger, detail, todaySession) {
  if (typeof fromLedger === "boolean") return fromLedger;
  if (typeof detail?.holdings?.pending_settlement === "boolean") return detail.holdings.pending_settlement;
  return todaySession?.status === "expiry_pending";
}

const plural = (n, unit) => (unit === "fly" ? (n === 1 ? "fly" : "flies") : n === 1 ? unit : `${unit}s`);

// The daily fund-allocation sizing (QQQ, XSP), or null for any other sizing method.
// ``basis`` is "today" (frozen snapshot), "projected" (live preview) or null (no equity).
export function fundSizing(detail) {
  const sizing = detail?.sizing;
  if (sizing?.method !== "fund_allocation") return null;
  return {
    amount: sizing.amount ?? null,
    units: sizing.units ?? null,
    unit: sizing.unit_label || "unit",
    basis: sizing.basis ?? null,
    percent: sizing.percent ?? null,
    // The per-strategy quantity cap (live default 1); units is already min(sizing, cap).
    cap: Number.isFinite(sizing.rule?.max_units) ? sizing.rule.max_units : null,
  };
}

// "N flies" / "1 spread", or an em dash when the position is unknown.
export function unitsText(n, unit) {
  return Number.isFinite(n) ? `${n} ${plural(n, unit)}` : "\u2014";
}

// "Fund $X \u00b7 N flies (today)" for the Strategies list; null when nothing is known.
export function fundLine(sizing, fmtUsd) {
  const f = fundSizing({ sizing });
  if (!f || f.amount == null) return null;
  return `Fund ${fmtUsd(f.amount)} \u00b7 ${unitsText(f.units, f.unit)}${f.basis ? ` (${f.basis})` : ""}`;
}

// Strategies removed from the app (ADR-0013: the SPY iron fly). The server may still
// list them until its own removal ships; the UI drops them everywhere. One that still
// reports running stays listed, so it can always be paused.
export const REMOVED_STRATEGIES = new Set(["spy_iron_fly"]);

const isRunning = (s) => Boolean(s?.controls ? s.controls.running : s?.running);

export function listedStrategies(strategies) {
  return (strategies || []).filter((s) => !REMOVED_STRATEGIES.has(s.key) || isRunning(s));
}

// Funds across fund-allocated strategies for the Strategies summary: the total, each
// strategy's share of equity, and whether the figures are today's snapshot or a
// projection. Null when no strategy sizes from the fund allocation.
export function fundTotals(strategies) {
  const parts = (strategies || [])
    .filter((s) => s.ready && !s.archived)
    .map((s) => ({ key: s.key, name: s.name, universe: s.universe, f: fundSizing(s) }))
    .filter((p) => p.f);
  if (!parts.length) return null;
  const known = parts.filter((p) => p.f.amount != null);
  const bases = [...new Set(known.map((p) => p.f.basis).filter(Boolean))];
  return {
    amount: known.length === parts.length ? Math.round(known.reduce((a, p) => a + p.f.amount, 0) * 100) / 100 : null,
    basis: bases.length === 1 ? bases[0] : null,
    parts: parts.map((p) => ({ key: p.key, label: p.universe?.[0] || p.name, percent: p.f.percent })),
  };
}

// A strategy card's "Today" figure from its live-positions row: realized today plus
// open P&L marked to mid by the server, with the two parts for the breakdown. Without
// a live row (not tracked here, or not polled yet) it falls back to the realized
// figure only and says so. ``approximate`` follows the server's flag for an unquoted
// long leg; ``pending`` means some contracts still await their expiration outcome.
// The booked entry credit for today's session, from the summary's
// session.entry_credit ({per_unit, quantity, multiplier, total}); null when the
// server gives none. Nothing is inferred from P&L or legs: per_unit is the actual fill.
// Parts for display: amount "$3,320", price "3.32", qty "10", multiplier 100 (or null).
export function netCreditParts(entry) {
  if (!entry) return null;
  const { per_unit: perUnit, quantity, multiplier, total } = entry;
  if (!Number.isFinite(perUnit) || !Number.isFinite(quantity) || quantity <= 0) return null;
  const value = Number.isFinite(total)
    ? total
    : Number.isFinite(multiplier) ? Math.round(perUnit * quantity * multiplier * 100) / 100 : null;
  if (value == null) return null;
  const qty = Number.isInteger(quantity) ? String(quantity) : String(Number(quantity.toFixed(4)));
  const cents = Number.isInteger(Math.round(value * 100) / 100) ? 0 : 2;
  const amount = value.toLocaleString("en-US", { style: "currency", currency: "USD", minimumFractionDigits: cents, maximumFractionDigits: cents });
  // At least cents, up to four places, so a sub-cent combo fill is not rounded away.
  const price = perUnit.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 4, useGrouping: false });
  return { value, amount, price, qty, multiplier: Number.isFinite(multiplier) ? multiplier : null };
}

// "Net credit 3.32 × 10 = $3,320", or null.
export function netCreditText(entry) {
  const c = netCreditParts(entry);
  return c ? `Net credit ${c.price} × ${c.qty} = ${c.amount}` : null;
}

// P&L as a percent of a fund amount (3.08 for 3.08%), or null when either is unknown.
export function pnlPercent(value, fund) {
  if (!Number.isFinite(value) || !Number.isFinite(fund) || fund <= 0) return null;
  return (value / fund) * 100;
}

// Sum of the finite values, or null when there are none.
export function sumKnown(values) {
  const known = values.filter(Number.isFinite);
  return known.length ? known.reduce((a, b) => a + b, 0) : null;
}

// Track-record figures from /api/strategies/{key}/record, whatever its source:
// recorded sessions or paper trades (dollar drawdown) or a backtest (percent drawdown).
// Null when there is nothing countable (external runner, no results, unavailable).
export function recordFigures(record) {
  if (!record) return null;
  const isBacktest = record.source === "backtest";
  const count = isBacktest ? record.trades : record.sessions;
  if (!["backtest", "paper", "sessions"].includes(record.source) || !Number.isFinite(count) || count <= 0) return null;
  const winRate = Number.isFinite(record.win_rate) ? record.win_rate : null;
  const wins = Number.isFinite(record.wins) ? record.wins : winRate != null ? Math.round(winRate * count) : null;
  return {
    source: record.source,
    count,
    unit: isBacktest ? "trades" : "sessions",
    wins,
    winRate,
    drawdownUsd: isBacktest ? null : Number.isFinite(record.max_drawdown) ? record.max_drawdown : null,
    drawdownPct: isBacktest && Number.isFinite(record.max_drawdown_pct) ? record.max_drawdown_pct : null,
    net: Number.isFinite(record.net_pnl) ? record.net_pnl : null,
    since: record.first_date || null,
  };
}

const ALONE = { open: "a trade is still open", pending: "a trade isn't booked yet", unknown: "the app can't tell if a trade is open" };
// "pending" may already be in the figure (provisional since the day before), so it isn't said to be missing.
const BESIDE = { open: "without what is still open", pending: "a trade isn't booked yet, this can change", unknown: ALONE.unknown };

// A strategy's month or year as its card shows it: {value, note}. The server's 0 with only an
// open trade behind it is not a result.
export function periodFigure(s, span) {
  const value = s?.[`${span}_pnl`];
  const n = unpricedCount(s, `${span}_unpriced_count`);
  const state = tradeState(s);
  // The server's 0 is a result only when no trade is behind it.
  const none = Boolean(state) && value === 0 && !n;
  const provisional = s?.session?.pnl_status === "provisional";
  return { value: none ? null : value, note: [unpricedNote(n, value != null), provisional && state !== "open" ? value != null && "today's part is provisional"
    : (none ? ALONE : value != null ? BESIDE : {})[state]].filter(Boolean).join(", ") || null };
}

// Only what really happened: a server without recorded results answers with a backtest's
// record, which must never stand among a strategy's own figures.
export const realRecord = (record) => (record?.source === "backtest" ? null : recordFigures(record));

// Tooltip for a card's Today figure. `liveFailed` means the live-positions poll is
// failing, as opposed to not having answered yet.
export function todayTitle(today, { externalRunner = false, liveFailed = false } = {}) {
  if (today.provisional) return "Provisional: the result of a spread held to expiry, booked after the close; replaced by the confirmed figure once the broker settles it";
  if (!today.live) {
    if (externalRunner) return "Tracked by the external runner, not this app";
    return liveFailed ? "Realized P&L today. Live P&L unavailable" : "Realized P&L today; live open P&L not loaded yet";
  }
  const parts = ["Realized today plus open P&L marked to the current mid"];
  if (today.value == null && today.open == null) parts.push("Open P&L is unavailable until every open leg has a quote");
  if (today.reason) parts.push(today.reason);
  if (today.pending) parts.push("Excludes contracts awaiting their expiration outcome");
  return parts.join(". ");
}

// A P&L figure the server books provisionally (a QQQ spread held to expiry: the max loss,
// booked after the close and replaced by the confirmed figure the next morning).
export const isProvisional = (row) => row?.pnl_status === "provisional";

export function todayPnl(liveRow, realizedFallback = null, fallbackProvisional = false) {
  if (!liveRow) {
    const realized = Number.isFinite(realizedFallback) ? realizedFallback : null;
    return { value: realized, realized, open: null, live: false, approximate: false, reason: null, pending: false,
      provisional: realized != null && fallbackProvisional };
  }
  const provisional = isProvisional(liveRow) && Number.isFinite(liveRow.realized_pnl);
  const realized = Number.isFinite(liveRow.realized_pnl) ? liveRow.realized_pnl : null;
  const open = Number.isFinite(liveRow.unrealized_pnl) ? liveRow.unrealized_pnl : null;
  const approximate = Boolean(liveRow.approximate && open != null);
  return {
    value: realized != null && open != null ? Math.round((realized + open) * 100) / 100 : null,
    realized,
    open,
    live: true,
    approximate,
    reason: approximate ? liveRow.approximate_reason || null : null,
    // A provisionally booked expiry is counted, not pending.
    pending: !provisional && Boolean(liveRow.expiry_unconfirmed || liveRow.expiry?.status === "expiry_pending"),
    provisional,
  };
}

// The provisional part of a set of today figures, or null when none is provisional.
export function provisionalPart(todays) {
  return sumKnown((todays || []).filter((t) => t?.provisional).map((t) => t.value));
}

// The strategy's own risk rules from /api/strategies/{key}/risk, or null. Only the
// strategy-specific shape (source "strategy", XSP and QQQ) is read: the old generic
// engine response reported equity 0, a 0 limit and "halted" for these strategies, so it
// is never shown. Missing figures stay null rather than becoming 0.
export function riskFigures(risk) {
  if (!risk || risk.source !== "strategy") return null;
  const num = (v) => (Number.isFinite(v) ? v : null);
  const limit = num(risk.daily_loss_limit);
  const realized = num(risk.realized_today);
  // Share of the daily-loss limit used by today's realized loss (0–100+), when both exist.
  const used = limit != null && limit !== 0 && realized != null && realized < 0
    ? (Math.abs(realized) / Math.abs(limit)) * 100 : null;
  return {
    halted: risk.halted === true,
    haltReason: risk.halt_reason || null,
    dailyLossLimit: limit != null && limit !== 0 ? -Math.abs(limit) : null,
    dailyLossRule: risk.daily_loss_rule || null,
    limitUsedPct: used,
    realizedToday: realized,
    equity: num(risk.equity),
    equitySource: risk.equity_source || null,
    equityBasis: risk.equity_basis === "today" ? "Today's 09:30 snapshot"
      : risk.equity_basis === "projected" ? "Projected at live equity" : null,
    maxRisk: num(risk.max_risk),
    maxRiskRule: risk.max_risk_rule || null,
    openPositions: Number.isFinite(risk.open_positions) ? risk.open_positions : null,
    breached: risk.daily_loss_breached === true,
    sessionStatus: risk.session_status || null,
  };
}

// A QQQ spread knowingly held to expiry at max loss (it couldn't close below the $1.00
// cap), from a session row, session.today or the summary's session block. Null unless
// the held_* fields are present: status "expiry_pending" alone is the generic
// awaiting-expiry state (XSP) and keeps its own wording. `settled` once the next
// morning's reconciler has booked it.
export function heldToExpiry(row) {
  if (!row) return null;
  // ADR-0022: held_kind "otm" (expires worthless, +credit), "itm" (max loss) or "pin"
  // (between the strikes, or moneyness unknown: no figure until the broker reports).
  // Older rows carry only held_expected_pnl and were always max-loss days.
  const kind = ["otm", "itm", "pin", "one_leg"].includes(row.held_kind) ? row.held_kind
    : Number.isFinite(row.held_expected_pnl) ? "itm" : null;
  if (!kind) return null;
  return {
    kind,
    expectedPnl: Number.isFinite(row.held_expected_pnl) ? row.held_expected_pnl : null,
    settles: row.held_settles || "awaiting broker exercise/assignment",
    settlesOn: row.held_settles_on || null,
    reason: row.held_reason || row.reason || null,
    settled: row.status === "settled",
  };
}

// A trade that went into its expiry with a result nobody can know before the broker reports
// it (a pin, or the sold option already closed by Alpaca). The server's figure is 0 then.
export function resultOpen(session) {
  const h = heldToExpiry(session);
  return Boolean(h) && !h.settled && h.expectedPnl === null && session.pnl_status !== "provisional";
}
// The live-positions rows without those figures: unknown, not $0. A row the server already
// counts as unpriced stays as it is, so it isn't reported a second time as missing.
export function withoutOpenResults(rows, strategies) {
  const open = new Set((strategies || []).filter((s) => resultOpen(s?.session)).map((s) => s.key));
  if (!rows || !open.size) return rows;
  return Object.fromEntries(Object.entries(rows).map(([key, r]) => [key, r && open.has(key) && !unpricedCount(r) ? { ...r, realized_pnl: null, unrealized_pnl: null } : r]));
}

// "Tue, Dec 15" for an ISO session date, or null.
export function sessionDayLabel(iso) {
  if (!iso || !/^\d{4}-\d{2}-\d{2}$/.test(iso)) return null;
  return new Date(iso + "T12:00:00Z").toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" });
}

// Strategy notices for the app-wide banner, from the /api/strategies list's
// strategy-neutral `notices` ([{strategy_key, kind, level "warn" | "info", text, data}]).
// E.g. QQQ shares left open after a pin day (kind "delivered_shares", level "warn"), whose
// text already includes the XSP buying-power note. Empty list when there is nothing to show.
export function strategyNotices(directory) {
  return (directory?.notices || [])
    .filter((n) => n && typeof n.text === "string" && n.text.trim())
    .map((n, i) => ({
      key: `${n.strategy_key || "app"}:${n.kind || "notice"}:${i}`,
      level: n.level === "warn" ? "warn" : "info",
      text: n.text.trim(),
      strategyKey: n.strategy_key || null,
      kind: n.kind || null,
    }));
}

// The account's P&L this month and this year: the strategies' own MTD and YTD
// figures (New York dates, net of fees) added up, so they match the Strategies page.
// Every ready strategy counts, archived ones included (their past P&L is the account's);
// each figure includes today's, as the strategies' calendars do.
// Not the change in broker equity, which deposits and withdrawals would distort.
// `missing` counts trading strategies without a figure, so a partial sum can say so.
export function accountPeriods(strategies) {
  const trading = (strategies || []).filter((s) => s && s.ready);
  const month = trading.map((s) => s.month_pnl);
  const year = trading.map((s) => s.year_pnl);
  const monthUnpriced = sumUnpriced(trading, "month_unpriced_count");
  const yearUnpriced = sumUnpriced(trading, "year_unpriced_count");
  return {
    month: sumKnown(month),
    year: sumKnown(year),
    // A strategy with nothing but unpriced trades is covered by the counts below instead.
    missing: trading.filter((s) => (!Number.isFinite(s.month_pnl) && !unpricedCount(s, "month_unpriced_count"))
      || (!Number.isFinite(s.year_pnl) && !unpricedCount(s, "year_unpriced_count"))).length,
    ...(monthUnpriced ? { monthUnpriced } : {}),
    ...(yearUnpriced ? { yearUnpriced } : {}),
  };
}

// The daily cap for the Strategies list: "1 fly/day", "No new entries" for 0, null when
// the strategy has no cap (paper with none set).
export function capLine(cap, unit) {
  if (!Number.isInteger(cap) || cap < 0) return null;
  return cap === 0 ? "No new entries" : `${unitsText(cap, unit)}/day`;
}
