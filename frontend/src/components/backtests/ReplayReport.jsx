import { useId, useMemo } from "react";
import { Area, AreaChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { signedUsd, usd } from "../strategyUi.jsx";
import "./replayReport.css";

const startLabel = "Before first session";
const axisUsd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", notation: "compact", maximumFractionDigits: 1 });
const sessionDate = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const chartDate = (date) => date === startLabel ? "Start" : sessionDate.format(new Date(date + "T12:00:00Z"));

function CurveTooltip({ active, payload, formatValue }) {
  if (!active || !payload?.length) return null;
  const row = payload[0].payload;
  return (
    <div className="replay-tooltip">
      <span>{row.date === startLabel ? startLabel : chartDate(row.date)}</span>
      <strong>{formatValue(row.value)}</strong>
    </div>
  );
}

export function PerformanceCurve({ rows, initialEquity }) {
  const titleId = useId();
  const start = initialEquity ?? 0;
  const title = initialEquity == null ? "Cumulative net P&L" : "Account equity";
  const data = useMemo(() => [
    { date: startLabel, value: start },
    ...rows.map(({ date, cumulative }) => ({ date, value: start + cumulative })),
  ], [rows, start]);
  return (
    <figure className="replay-curve" aria-labelledby={titleId}>
      <figcaption id={titleId}>{title}</figcaption>
      {rows.some((row) => row.traded) ? (
        <ResponsiveContainer width="100%" height={200}>
          <AreaChart data={data} accessibilityLayer aria-label={`${title} in dollars by session`}
            margin={{ top: 10, right: 10, bottom: 0, left: 0 }}>
            <CartesianGrid vertical={false} stroke="var(--border-soft)" />
            <XAxis dataKey="date" tickFormatter={chartDate} tick={{ fontSize: 11, fill: "var(--muted)" }}
              minTickGap={35} tickMargin={8} tickLine={false} axisLine={false} />
            <YAxis domain={["auto", "auto"]} tickFormatter={(n) => axisUsd.format(n)}
              tick={{ fontSize: 11, fill: "var(--muted)" }} width={55} tickLine={false} axisLine={false} />
            <Tooltip content={<CurveTooltip formatValue={initialEquity == null ? signedUsd : usd} />}
              cursor={{ stroke: "var(--faint)", strokeDasharray: "3 3" }} />
            <ReferenceLine y={start} stroke="var(--faint)" strokeDasharray="4 4" />
            <Area type="linear" dataKey="value" name={title} stroke="var(--accent)" baseValue={initialEquity}
              fill="var(--accent)" fillOpacity={0.08} strokeWidth={1.8} activeDot={{ r: 3 }} isAnimationActive={false} />
          </AreaChart>
        </ResponsiveContainer>
      ) : <p className="muted">No traded sessions in this replay.</p>}
    </figure>
  );
}
