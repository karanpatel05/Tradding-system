// The Backtests tab's two charts: return over drawdown, and one small equity curve per
// strategy.
import { useEffect, useMemo, useState } from "react";
import { Bar, BarChart, Cell, LabelList, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { equityRows, formatDay, money, moneyAxis, ratio, ratioRows, timeAxis, tone, twoLines } from "./comparisonData.js";

const compact = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", notation: "compact", maximumFractionDigits: 1 });
const axisMoney = (v) => compact.format(v).replace("-", "−");
const tick = { fontSize: 11, fill: "var(--muted)" };

function useNarrow() {
  const query = "(max-width: 600px)";
  const [narrow, setNarrow] = useState(() => typeof window !== "undefined" && window.matchMedia(query).matches);
  useEffect(() => {
    const media = window.matchMedia(query);
    const update = () => setNarrow(media.matches);
    update();
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);
  return narrow;
}

function RatioTip({ active, payload }) {
  const row = active && payload?.[0]?.payload;
  if (!row) return null;
  return (
    <div className="cmp-tip">
      <b>{row.name}</b>
      <span>Return/drawdown {ratio(row.value)}</span>
      <span>Total {money(row.total)} · max drawdown {money(row.drawdown)}</span>
      {row.flag && <span className="cmp-flag">{row.flag}</span>}
    </div>
  );
}

function NameTick({ x, y, payload, limit }) {
  const lines = twoLines(payload.value, limit);
  return (
    <text x={x} y={y} textAnchor="end" fontSize={11} fill="var(--muted)">
      {lines.map((line, i) => <tspan key={line} x={x} dy={i ? 13 : lines.length > 1 ? -3 : 4}>{line}</tspan>)}
    </text>
  );
}

export function RatioChart({ strategies }) {
  const narrow = useNarrow();
  const rows = useMemo(() => ratioRows(strategies), [strategies]);
  if (!rows.length) return <p className="cmp-sub">No strategy here has a drawdown to divide by.</p>;
  return (
    <ResponsiveContainer width="100%" height={rows.length * 36 + 12}>
      <BarChart data={rows} layout="vertical" margin={{ top: 4, right: 48, bottom: 4, left: 0 }} accessibilityLayer
        aria-label="Return divided by max drawdown, highest first">
        <defs>
          <pattern id="cmp-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <rect width="6" height="6" fill="var(--surface-3)" />
            <rect width="2" height="6" fill="var(--amber)" />
          </pattern>
        </defs>
        <XAxis type="number" hide domain={[(low) => Math.min(0, low), (high) => Math.max(0, high)]} />
        <YAxis type="category" dataKey="name" width={narrow ? 122 : 186} interval={0} tick={<NameTick limit={narrow ? 18 : 40} />}
          tickLine={false} axisLine={false} />
        <ReferenceLine x={0} stroke="var(--border-strong)" />
        <Tooltip cursor={{ fill: "var(--surface-2)" }} content={<RatioTip />} />
        <Bar dataKey="value" barSize={14} radius={3} isAnimationActive={false}>
          {rows.map((row) => <Cell key={row.name} fill={row.flag ? "url(#cmp-hatch)" : "var(--accent)"} />)}
          <LabelList dataKey="value" position="right" formatter={ratio} fill="var(--text)" fontSize={11} />
        </Bar>
      </BarChart>
    </ResponsiveContainer>
  );
}

function CurveTip({ active, payload }) {
  const row = active && payload?.[0]?.payload;
  if (!row) return null;
  return (
    <div className="cmp-tip">
      <b>{money(row.value)}</b>
      <span>{formatDay(row.date)}</span>
    </div>
  );
}

function Curve({ strategy, axis }) {
  const rows = useMemo(() => equityRows(strategy.equity), [strategy.equity]);
  const dollars = useMemo(() => moneyAxis(strategy.equity.values), [strategy.equity]);
  const total = strategy.stats.total;
  return (
    <figure className="cmp-curve">
      <figcaption>
        <span>{strategy.name}{strategy.flag && <span className="cmp-flag">{strategy.flag}</span>}</span>
        <span className={tone(total)}>{money(total)}</span>
      </figcaption>
      <ResponsiveContainer width="100%" height={132}>
        <LineChart data={rows} margin={{ top: 6, right: 6, bottom: 0, left: 0 }} accessibilityLayer
          aria-label={"Cumulative P&L of " + strategy.name + ", ending at " + money(total)}>
          <XAxis dataKey="t" type="number" scale="time" domain={axis.domain} ticks={axis.ticks} tick={tick} tickLine={false}
            axisLine={{ stroke: "var(--border)" }} tickFormatter={(t) => new Date(t).getUTCFullYear()} />
          <YAxis width={50} ticks={dollars.ticks} domain={dollars.domain} interval={0} tick={tick} tickLine={false}
            axisLine={false} tickFormatter={axisMoney} />
          <ReferenceLine y={0} stroke="var(--faint)" strokeDasharray="3 3" />
          <Tooltip content={<CurveTip />} cursor={{ stroke: "var(--border-strong)" }} />
          <Line dataKey="value" stroke="var(--accent)" strokeWidth={1.6} dot={false} activeDot={{ r: 3 }} isAnimationActive={false} />
        </LineChart>
      </ResponsiveContainer>
    </figure>
  );
}

export function EquityCurves({ strategies }) {
  const axis = useMemo(() => timeAxis(strategies), [strategies]);
  return (
    <div className="cmp-curves">
      {strategies.map((s) => <Curve key={s.strategy} strategy={s} axis={axis} />)}
    </div>
  );
}
