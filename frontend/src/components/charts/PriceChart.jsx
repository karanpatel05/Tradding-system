import { useEffect, useMemo, useRef, useState } from "react";
import Drawings from "./Drawings.jsx";
import { axisFontSize, barIndexAt, chartWindow, clampPriceScale, crossovers, defaultViewLength, heikinAshi, labelGaps, logPriceTicks, makeScale, onTimeTick, priceTicks, resizeViewLength, rsi, timeTickMinutes, timeTickStride, viewWindow, wheelBars, zoomChartView } from "./chartMath.js";
import { PRICE_STUDIES, intervals, studyLabel, studyLines } from "./chartData.js";
import { clearHover, publishHover, useHoverTime } from "./syncStore.js";
import { nextSessionClose } from "./sessionCalendar.js";
import { OVERLAY_COLORS, badgeModel, bannerBadge, entryTimes, layoutTags, overlayBands, overlayLines, pnlByBar, secondHue, seriesStrategies, tagText } from "./chartOverlay.js";

const C = {
  grid: "#18181b", axis: "#71717a", cross: "#52525b", tag: "#27272a", entry: "#7aa2ff",
  rsi: "#b58cff", alert: "#f5b84a", bg: "#09090b", ink: "#06231b", inkDown: "#2a0a10", line: "#5ec8f5",
};
const INTERVAL_MS = { "1m": 60e3, "5m": 300e3, "15m": 900e3, "30m": 1800e3, "1h": 3600e3 };
const clock = new Intl.DateTimeFormat("en-US", {timeZone:"America/New_York",hour:"2-digit",minute:"2-digit",hour12:false});
const dayFmt = new Intl.DateTimeFormat("en-US", {timeZone:"America/New_York",weekday:"short",day:"numeric",month:"short"});
const money = n => (n >= 0 ? "+$" : "-$") + Math.abs(n).toLocaleString("en-US", {minimumFractionDigits:2, maximumFractionDigits:2});
const ink = hex => { const n = parseInt(hex.slice(1,7),16); return ((n>>16)*299+((n>>8)&255)*587+(n&255)*114)/1000 > 140 ? "#0b0f14" : "#ffffff"; };

// Polyline point strings for a series, split wherever it has gaps (nulls).
function segments(values, start, end, x, y) {
  const out = []; let cur = [];
  for (let i = start; i < end; i++) {
    const v = values[i];
    if (v == null || !Number.isFinite(v)) { if (cur.length) { out.push(cur.join(" ")); cur = []; } continue; }
    cur.push(x(i-start).toFixed(1)+","+y(v).toFixed(1));
  }
  if (cur.length) out.push(cur.join(" "));
  return out;
}

// Ticks once a second on its own so the rest of the chart does not re-render.
function Countdown({endsAt, intervalMs, x, y, color, fontSize}) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => { const id = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(id); }, []);
  const left = endsAt - now;
  if (left <= 0 || left > intervalMs) return null;
  const s = Math.floor(left/1000), text = (s >= 3600 ? Math.floor(s/3600)+":" : "") + String(Math.floor(s/60)%60).padStart(2,"0")+":"+String(s%60).padStart(2,"0");
  return <text x={x} y={y} style={{fill:color, fontSize}}>{text}</text>;
}

export default function PriceChart({pane, paneId, bars, tool, drawingProps, onRemove, onEditStudy, position, live,
  settings, onSettings, alerts = [], resetToken, onContextMenu, overlay = null}) {
  const {interval, studies, symbol} = pane;
  const S = settings;
  const limit = (n, min, max) => Math.max(min, Math.min(max, n));
  const total = bars.length;
  const [view, saveView] = useState({ length: 80, endTime: null, futureSlots: 0, scale: 1 });
  const { scale } = view;
  const { length, offset, end, start, minOffset } = chartWindow(bars, view);
  const clampOffset = (o, len) => viewWindow(total, len, o).offset;
  function setView(update) {
    saveView(old => {
      const next = typeof update === "function" ? update({ ...chartWindow(bars, old), scale: old.scale }) : update;
      const offset = clampOffset(next.offset, next.length);
      const endTime = offset > 0 ? bars[total - 1 - offset]?.time : null;
      return { length: next.length, endTime, futureSlots: Math.max(0, -offset), scale: next.scale ?? old.scale };
    });
  }
  const plot = useRef(null);
  const [size,setSize] = useState({width:580,height:240,fullscreen:false});
  const sizedWidth = useRef(0);   // chart width the current candle count was sized for
  useEffect(()=>{
    function measure() {
      const {width,height} = plot.current.getBoundingClientRect();
      if(!width || !height) return;
      setSize({width,height,fullscreen:Boolean(document.fullscreenElement)});
      // Candle width stays constant: the first measure sizes the view to the chart, and any
      // later width change (expand, collapse, window resize) scales the candle count with it.
      const prev = sizedWidth.current;
      if (Math.abs(width - prev) < 1) return;
      sizedWidth.current = width;
      saveView(old => ({...old, length: prev ? resizeViewLength(old.length, prev, width) : defaultViewLength(width)}));
    }
    const observer = new ResizeObserver(measure);
    observer.observe(plot.current);
    document.addEventListener("fullscreenchange", measure);
    return ()=>{
      observer.disconnect();
      document.removeEventListener("fullscreenchange", measure);
    };
  },[]);

  const rsiStudy = studies.find(s => s.visible && s.type === "RSI");
  const volume = studies.find(s => s.visible && s.type === "Volume");
  const axisFont = axisFontSize(size.width, size.height, size.fullscreen);
  const axisPx = px => Math.round(px * axisFont / 11);
  const axisW = axisPx(62), axisH = axisPx(25);
  const axisX = Math.max(30,size.width-axisW);
  const plotBottom = size.height-axisH;
  const priceLabelX = axisX+axisPx(6), labelOffset = axisPx(4);
  const timeLabelY = size.height-axisPx(8);
  const rsiH = rsiStudy ? Math.min(90, Math.max(56, size.height*0.18)) : 0;
  const rsiTop = plotBottom - rsiH;
  // Strategy P&L (ADR-0028): a thin pane above RSI with today's series and a zero line.
  const [pnlSource = null, ...pnlOthers] = seriesStrategies(overlay?.overlay);
  const pnlH = pnlSource ? Math.min(70, Math.max(44, size.height*0.13)) : 0;
  const pnlTop = rsiTop - pnlH;
  const volBase = pnlTop - 4;
  const volMax = volume ? 34 : 0;
  const priceTop = axisPx(14);
  const priceHeight = Math.max(40, volBase - (volume ? volMax + 8 : 0) - priceTop);

  const drag = useRef(null);
  const touches = useRef(new Map());
  const pinch = useRef(null);
  const [hover, setHover] = useState(null);
  const [priceShift,setPriceShift] = useState(0);
  const [cursorY,setCursorY] = useState(0);
  const [cursorX,setCursorX] = useState(0);
  const [nearBottom,setNearBottom] = useState(false);
  function resetView() { setView({length:defaultViewLength(sizedWidth.current || 800),offset:0,scale:1}); setPriceShift(0); setHover(null); }
  useEffect(() => { if (resetToken) resetView(); }, [resetToken]); // eslint-disable-line react-hooks/exhaustive-deps
  function zoom(factor, anchor, from) {
    setView(current => zoomChartView(total, from ?? current, factor, anchor));
    setHover(null);
  }
  const wheelCarry = useRef(0);   // sub-candle trackpad distance carried between wheel events
  const viewLength = useRef(length); viewLength.current = length;
  const scroll = dir => setView(old=>({...old,offset:clampOffset(old.offset+dir*Math.max(1,Math.round(old.length/5)), old.length)}));
  useEffect(() => {
    const svg = plot.current;
    function wheel(event) {
      event.preventDefault();
      const rect = svg.getBoundingClientRect();
      const anchor = limit((event.clientX-rect.left)/(Math.max(30,rect.width-axisW)),0,1);
      if (Math.abs(event.deltaX)>Math.abs(event.deltaY)) {
        const {bars, carry} = wheelBars(wheelCarry.current, event.deltaX, event.deltaMode, Math.max(30,rect.width-axisW), viewLength.current);
        wheelCarry.current = carry;
        if (bars) setView(old=>({...old,offset:clampOffset(old.offset-bars, old.length)}));
      } else if (event.deltaY) {
        zoom(event.deltaY>0?1.15:1/1.15,anchor);
      }
    }
    svg.addEventListener("wheel",wheel,{passive:false});
    return ()=>svg.removeEventListener("wheel",wheel);
  },[total, bars[0].time, bars.at(-1).time, axisW]); // eslint-disable-line react-hooks/exhaustive-deps

  // Price studies -> drawn lines (nulls skipped). RSI in its own pane.
  const series = useMemo(() => studies.filter(s => s.visible && PRICE_STUDIES.has(s.type)).map(s => ({...s, lines:studyLines(bars,s)})), [bars, studies]);
  const rsiValues = useMemo(() => rsiStudy ? rsi(bars.map(b=>b.close), rsiStudy.period || 14) : null, [bars, rsiStudy]);
  const signals = useMemo(() => {
    if (!S.crossMarkers) return [];
    const emas = series.filter(s => s.type === "EMA" && s.markers !== false).sort((a,b) => a.period-b.period);
    if (emas.length < 2 || emas[0].period === emas[1].period) return [];
    return crossovers(emas[0].lines[0].values, emas[1].lines[0].values);
  }, [series, S.crossMarkers]);
  // Heikin Ashi changes only what is drawn; readout, tags and alerts use real prices.
  const drawBars = useMemo(() => S.type === "Heikin Ashi" ? heikinAshi(bars) : bars, [bars, S.type]);

  const visible = bars.slice(start,end);
  const drawn = drawBars.slice(start,end);
  const showPosition = S.positionLine && position?.avg;
  const lows = drawn.map(b => b.low), highs = drawn.map(b => b.high);
  if (showPosition) { lows.push(position.avg); highs.push(position.avg); }
  // Strike and breakeven lines join the price range when near the market (within 3%), so
  // a far wing doesn't squash the candles; farther lines are drawn only when in view.
  const stratLines = overlayLines(overlay?.overlay);
  const bands = overlayBands(overlay?.overlay);
  const lastClose = bars.at(-1)?.close;
  stratLines.forEach(l => { if (lastClose && Math.abs(l.price/lastClose-1) <= 0.03) { lows.push(l.price); highs.push(l.price); } });
  const studyRange = series.flatMap(s => s.lines.flatMap(l => l.values.slice(start,end))).filter(Number.isFinite);
  const min = priceShift + Math.min(...lows, ...studyRange);
  const max = priceShift + Math.max(...highs, ...studyRange);
  const center = (max+min)/2;
  const halfRange = ((max-min)*0.54 || 0.01) * scale;
  const low = Math.max(1e-6, center-halfRange), high = center+halfRange;
  const sc = makeScale({low, high, top:priceTop, height:priceHeight, mode:S.scale, base:visible[0]?.close});
  const y = sc.y;
  // Round-number price labels, as many as fit: a taller chart shows more of them. Percent mode
  // puts the round numbers on the percent change; log mode spaces them evenly in log space.
  const priceLabels = (() => {
    const gap = labelGaps(axisFont).price, base = visible[0]?.close;   // as many labels as fit
    if (sc.mode === "percent" && base) {
      const pct = p => (p / base - 1) * 100;
      return priceTicks(pct(low), pct(high), priceHeight, gap).map(v => base * (1 + v / 100));
    }
    if (sc.mode === "log") return logPriceTicks(low, high, priceHeight, gap);   // evenly spaced on screen
    return priceTicks(low, high, priceHeight, gap);
  })();
  const step = axisX/length;   // one slot per candle at this zoom; slots past the newest stay blank
  const x = i => (i+0.5)*step;
  const maxVolume = Math.max(1,...visible.map(b=>b.volume));
  const ry = v => rsiTop + 8 + (rsiH-14) * (100-v)/100;
  const pnlValues = useMemo(() => pnlSource ? pnlByBar(pnlSource.series, bars, INTERVAL_MS[interval]) : null, [pnlSource, bars, interval]);
  const otherPnl = pnlOthers.map(s => ({ s, values: pnlByBar(s.series, bars, INTERVAL_MS[interval]), color: secondHue(s.key)?.breakeven || "#8b8b94" }));
  const pnlShown = pnlValues ? [pnlValues, ...otherPnl.map(o => o.values)].flatMap(v => v.slice(start, end)).filter(Number.isFinite) : [];
  const pnlLo = Math.min(0, ...pnlShown), pnlHi = Math.max(0, ...pnlShown);
  const py2 = v => pnlTop + 6 + (pnlH-12) * (pnlHi === pnlLo ? 0.5 : (pnlHi - v)/(pnlHi - pnlLo));
  const entries = entryTimes(overlay?.overlay).map(t => barIndexAt(bars, t) - start).filter(i => i >= 0 && i < (end - start));
  const badges = (overlay?.overlay?.strategies || []).map(s => ({ ...badgeModel(s), hue: secondHue(s?.key)?.breakeven }));
  const flags = (overlay?.overlay?.strategies || []).map(bannerBadge).filter(Boolean);
  // The pin/shares notice is the app-wide banner above the page: bring it into view.
  const openNotice = () => document.querySelector(".strategy-notices")?.scrollIntoView({ block: "start", behavior: "smooth" });

  // Crosshair sync: publish the hovered bar; draw other panes' hovered time here.
  const [syncTime, syncSource] = useHoverTime();
  const hoverTime = hover !== null ? visible[hover]?.time : null;
  useEffect(() => { if (!S.syncCrosshair) return; if (hoverTime != null) publishHover(hoverTime, paneId); else clearHover(paneId); }, [hoverTime, S.syncCrosshair]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => () => clearHover(paneId), [paneId]); // remount/unmount: drop our stale sync time
  const syncIndex = S.syncCrosshair && syncTime != null && syncSource !== paneId && hover === null ? barIndexAt(bars, syncTime) - start : null;

  const shown = hover !== null ? Math.min(hover, visible.length-1)
    : (syncIndex !== null && syncIndex >= 0 && syncIndex < visible.length ? syncIndex : visible.length-1);
  const selected = visible[shown];
  const volumeNote = selected.hasTrades
    ? "Trade-built volume is provisional until candle history is refreshed."
    : undefined;
  const prevClose = bars[start + shown - 1]?.close;
  const change = prevClose ? selected.close - prevClose : null;
  const label = b => interval === "1D" ? b.session.slice(5) : clock.format(b.time);
  // As many time labels as fit, on round ET clock times (every 10 min, hourly, …); daily charts
  // and very dense views fall back to labelling every Nth candle.
  const timeGap = labelGaps(axisFont).time(label(visible.at(-1)).length);
  const tickMinutes = interval !== "1D" ? timeTickMinutes(step, timeGap, intervals[interval]) : null;
  const tickStride = timeTickStride(step, timeGap);
  const tickMargin = axisPx(20);
  const ticks = visible.flatMap((bar,index) => {
    const px = x(index);
    const on = tickMinutes ? onTimeTick(bar, tickMinutes) : (start + index) % tickStride === 0;
    return on && px >= tickMargin && px <= axisX - tickMargin ? [index] : [];
  });
  const hoverLabel = interval === "1D" ? selected.session : dayFmt.format(selected.time) + " · " + clock.format(selected.time) + " ET";
  const badgeWidth = Math.min(axisX, axisPx(interval === "1D" ? 80 : 150));
  const badgeLeft = limit(x(hover ?? 0) - badgeWidth / 2, 0, Math.max(0,axisX-badgeWidth));
  const lastBar = visible.at(-1);
  const hoverPrice = sc.invert(cursorY);
  const rsiNow = rsiValues?.[start+shown];
  const tag = (py, fill, text, textColor, extra) => py >= 6 && py <= volBase && <g>
    <rect x={axisX} y={py-axisPx(9)} width={axisW} height={axisPx(extra ? 30 : 18)} fill={fill}/>
    <text className="cx-axis-label" x={priceLabelX} y={py+labelOffset} style={{fill:textColor,fontWeight:600}}>{text}</text>{extra}</g>;
  const up = S.up, down = S.down;
  const intervalMs = INTERVAL_MS[interval];
  // Risk band (direction B): the x span of a strategy, from its entry candle's left edge to
  // its close candle's right edge; to the axis while it is still running past the last bar.
  // Null when it lies wholly outside the view.
  const timeSpan = (from, to) => {
    const i0 = from == null ? -1 : barIndexAt(bars, from) - start;
    if (i0 >= visible.length) return null;
    const x0 = i0 < 0 ? 0 : x(i0) - step/2;
    const newest = bars.at(-1);
    if (to == null || (newest && to > newest.time + (intervalMs || 0))) return { x0, x1: axisX };
    // The last bar that starts before the close: an extended-hours 16:00 bar is after the bell.
    const i1 = barIndexAt(bars, to - 1) - start;
    if (i1 < 0 || (from != null && barIndexAt(bars, from) > barIndexAt(bars, to - 1))) return null;
    return { x0, x1: Math.min(axisX, x(i1) + step/2) };
  };
  // Strike and breakeven tags, spread so none overlap each other or the last-price tag.
  const lastPos = lastBar ? y(lastBar.close) : null;
  const countdownShown = S.countdown && live && intervalMs;
  const overlayTags = layoutTags(
    stratLines.map(l => ({ ...l, y: y(l.price) })).filter(t => t.y >= priceTop && t.y <= volBase),
    { gap: axisPx(18), top: axisPx(9), bottom: volBase - axisPx(9),
      fixed: lastPos == null ? [] : countdownShown ? [lastPos, lastPos + axisPx(12)] : [lastPos] });
  const tagYs = overlayTags.flatMap(t => [t.ty, t.y]);

  function contextMenu(e) {
    e.preventDefault();
    const rect = e.currentTarget.getBoundingClientRect();
    const px = e.clientX-rect.left, py = e.clientY-rect.top;
    const i = limit(Math.floor(px/step), 0, visible.length-1);
    onContextMenu?.({x:e.clientX, y:e.clientY, price: py < volBase ? sc.invert(py) : lastBar.close, time: visible[i].time});
  }

  function startTouch(e) {
    if (e.pointerType !== "touch") return;
    const points = touches.current;
    if (points.size >= 2) { e.stopPropagation(); return; }
    points.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (points.size < 2) return;

    const [a, b] = points.values();
    const midX = (a.x + b.x) / 2 - e.currentTarget.getBoundingClientRect().left;
    pinch.current = {
      distance: Math.max(1, Math.hypot(a.x - b.x, a.y - b.y)),
      anchor: limit(midX / axisX, 0, 1),
      from: { length, offset, scale },
    };
    // Taking both captures also cancels an unfinished single-finger drawing.
    for (const id of points.keys()) e.currentTarget.setPointerCapture(id);
    drag.current = null;
    setHover(null);
    setNearBottom(false);
    e.stopPropagation();
  }

  function moveTouch(e) {
    if (e.pointerType !== "touch") return;
    const points = touches.current;
    if (points.has(e.pointerId)) points.set(e.pointerId, { x: e.clientX, y: e.clientY });
    const gesture = pinch.current;
    if (!gesture) return;
    e.stopPropagation();
    // After either finger lifts, wait for the next pinch or a fresh one-finger drag.
    if (points.size !== 2 || !points.has(e.pointerId)) return;
    const [a, b] = points.values();
    const distance = Math.max(1, Math.hypot(a.x - b.x, a.y - b.y));
    zoom(gesture.distance / distance, gesture.anchor, gesture.from);
  }

  function endPointer(e) {
    if (drag.current?.pointerId === e.pointerId) drag.current = null;
    touches.current.delete(e.pointerId);
    if (!touches.current.size) pinch.current = null;
  }

  return <><div className="cx-readout">
      <b>{symbol} · {interval}</b>
      {["O","H","L","C"].map((k,i)=><span key={k}>{k} <em className={selected.close>=selected.open?"up":"down"}>{[selected.open,selected.high,selected.low,selected.close][i].toFixed(2)}</em></span>)}
      {change!==null && <em className={change>=0?"up":"down"}>{change>=0?"+":""}{change.toFixed(2)} ({(change/prevClose*100).toFixed(2)}%)</em>}
      <span className="cx-readout-time">{label(selected)} ET</span>
      {badges.map((b,i)=><span key={i} className="cx-pnl-badge" data-state={b.state} title={b.title} aria-label={b.text}>
        {b.state!=="no_position" && <i className={"cx-pnl-dot "+b.state} aria-hidden="true"/>}
        <span className="cx-pnl-name" style={b.hue && b.state!=="no_position" ? {color:b.hue} : undefined}>{b.name}</span>
        {b.figure!=null && <b className={"cx-pnl-figure "+b.tone}>{b.figure}</b>}
        {b.note && <span className="cx-pnl-note">{b.note}</span>}</span>)}
      {flags.map((f,i)=><button key={"flag"+i} type="button" className="cx-pnl-badge flag" title={f.title} onClick={openNotice}>{f.text}</button>)}
      {!badges.length && overlay?.error && <span className="cx-pnl-badge muted" title={overlay.error}>Strategy P&L: —</span>}
    </div>
    <div className="cx-plot-wrap" onPointerLeave={()=>setNearBottom(false)} style={{"--cx-axis-font":axisFont+"px", "--cx-axis-width":axisW+"px", "--cx-axis-height":axisH+"px"}}>
    <div className="cx-study-values">{series.map(study=><div key={study.id}><i style={{background:study.color}}/>{studyLabel(study)} <b style={{color:study.color}}>{study.lines.map(l=>l.values[start+shown]).filter(Number.isFinite).map(v=>v.toFixed(2)).join(" · ")||"—"}</b>
        <button aria-label={"Settings for "+studyLabel(study)} onClick={()=>onEditStudy(study.id)}>⚙</button><button aria-label={"Remove "+studyLabel(study)} onClick={()=>onRemove(study.id)}>×</button></div>)}
      {volume && <div><i style={{background:C.axis}}/>Vol <b title={volumeNote}>{Math.round(selected.volume).toLocaleString()}</b><button aria-label="Remove volume" onClick={()=>onRemove(volume.id)}>×</button></div>}
    </div>
    <svg ref={plot} data-tool={tool} className="cx-plot" tabIndex={0} onContextMenu={contextMenu}
      onKeyDown={e=>{
        const direction = {ArrowLeft:1, ArrowRight:-1}[e.key];
        if (direction) { e.preventDefault(); scroll(direction); }
      }}
      onPointerDownCapture={startTouch} onPointerMoveCapture={moveTouch}
      onPointerDown={e=>{
        if(e.button!==0 || !e.isPrimary) return;
        const axis=e.target.dataset.axis;
        e.currentTarget.setPointerCapture(e.pointerId);
        if(axis){ drag.current={pointerId:e.pointerId,axis,x:e.clientX,y:e.clientY,length,offset,scale}; setHover(null); return; }
        drag.current={pointerId:e.pointerId,x:e.clientX,y:e.clientY,offset,priceShift,range:high-low};
      }}
      onPointerUp={endPointer} onPointerCancel={endPointer}
      onLostPointerCapture={e=>{ if (e.target === e.currentTarget) endPointer(e); }}
      viewBox={`0 0 ${size.width} ${size.height}`} preserveAspectRatio="none" role="img" aria-label={symbol+" "+interval+" "+S.type.toLowerCase()+" chart"}
      onPointerLeave={()=>setHover(null)} onPointerMove={e=>{
      const rect=e.currentTarget.getBoundingClientRect();
      setNearBottom(e.clientY-rect.top > plotBottom-90 && e.clientX-rect.left < axisX);
      if(drag.current?.pointerId === e.pointerId) {
        const d=drag.current;
        if(d.axis==="price"){
          const scale = clampPriceScale(d.scale * Math.exp((e.clientY-d.y)/140));
          saveView(old => ({ ...old, scale }));
          return;
        }
        if(d.axis==="time"){
          const next=limit(Math.round(d.length*Math.exp((d.x-e.clientX)/180)),Math.min(total,10),Math.min(total,400));
          setView({length:next,offset:clampOffset(d.offset,next)});
          return;
        }
        const shift=Math.round((e.clientX-d.x)*length/(Math.max(30,rect.width-axisW)));
        setView({length,offset:clampOffset(d.offset+shift,length)});
        setPriceShift(d.priceShift+(e.clientY-d.y)*d.range/(priceHeight));
        setHover(null);
        return;
      }
      if(e.clientX-rect.left>=axisX || e.clientY-rect.top>=plotBottom){setHover(null);return;}
      setCursorY(limit(e.clientY-rect.top,0,plotBottom));
      setCursorX(e.clientX-rect.left);
      setHover(Math.max(0,Math.min(visible.length-1,Math.floor((e.clientX-rect.left)/step))));
    }}>
      <defs>
        <linearGradient id={"cx-area-"+paneId} x1="0" x2="0" y1="0" y2="1"><stop offset="0%" stopColor={C.line} stopOpacity=".28"/><stop offset="100%" stopColor={C.line} stopOpacity="0"/></linearGradient>
        <clipPath id={"cx-prices-"+paneId}><rect width={axisX} height={priceTop+priceHeight}/></clipPath>
      </defs>
      {S.grid && ticks.map(i=><path key={i} d={`M${x(i)} 0V${plotBottom}`} stroke={C.grid}/>)}
      {priceLabels.map((price,i)=>{const py=y(price);return <g key={i}>{S.grid && <path d={`M0 ${py}H${axisX}`} stroke={C.grid}/>}{!tagYs.some(v=>Math.abs(v-py)<axisPx(13)) && <text className="cx-axis-label" x={priceLabelX} y={py+labelOffset}>{sc.label(price)}</text>}</g>})}
      {S.sessionBreaks && interval!=="1D" && visible.map((b,i)=>i>0 && b.session!==visible[i-1].session && <path key={"sb"+b.time} d={`M${x(i)-step/2} 0V${plotBottom}`} stroke="#2a3340" strokeDasharray="2 4"/>)}
      <path d={`M${axisX} 0V${plotBottom}M0 ${plotBottom}H${size.width}`} stroke="#1c232d"/>
      {volume && visible.map((b,i)=><rect key={"v"+b.time} x={x(i)-step*.32} y={volBase-volMax*b.volume/maxVolume} width={step*.64} height={volMax*b.volume/maxVolume} fill={b.close>=b.open?up:down} opacity=".22"/>)}
      <g clipPath={`url(#cx-prices-${paneId})`}>
      {(S.type==="Line" || S.type==="Area") ? (()=>{
        const pts = drawn.map((b,i)=>x(i).toFixed(1)+","+y(b.close).toFixed(1));
        return <g>{S.type==="Area" && <path d={`M${x(0)} ${volBase}L${pts.join("L")}L${x(drawn.length-1)} ${volBase}Z`} fill={`url(#cx-area-${paneId})`}/>}
          <polyline points={pts.join(" ")} fill="none" stroke={C.line} strokeWidth="1.8"/></g>;
      })() : drawn.map((b,i)=>{
        const isUp=b.close>=b.open, body=isUp?up:down, wick=isUp?S.wickUp:S.wickDown, w=step*.32;
        if (S.type==="OHLC bars") return <path key={b.time} d={`M${x(i)} ${y(b.high)}V${y(b.low)}M${x(i)-w} ${y(b.open)}H${x(i)}M${x(i)} ${y(b.close)}H${x(i)+w}`} stroke={body} strokeWidth={step>8?1.5:1}/>;
        const hollow = S.type==="Hollow candles" && isUp;
        return <g key={b.time}><path d={`M${x(i)} ${y(b.high)}V${y(b.low)}`} stroke={wick}/>
          <rect x={x(i)-w} y={y(Math.max(b.open,b.close))} width={w*2} height={Math.max(1,Math.abs(y(b.close)-y(b.open)))} rx={step>9?1:0} fill={hollow?C.bg:body} stroke={hollow?body:"none"}/></g>;
      })}
      {series.flatMap(s=>s.lines.flatMap(l=>segments(l.values,start,end,x,y).map((pts,k)=><polyline key={s.id+l.key+k} points={pts} fill="none" stroke={l.color} strokeWidth={l.width} strokeDasharray={l.dash}/>)))}
      {bands.map(b=>{
        const sp=timeSpan(b.start,b.end); if(!sp) return null;
        const top=y(b.hi), bottom=y(b.lo);
        return <rect key={"band"+b.key} pointerEvents="none" x={sp.x0} y={top} width={Math.max(0,sp.x1-sp.x0)} height={Math.max(1,bottom-top)} fill={b.fill || OVERLAY_COLORS.band}/>;
      })}
      {stratLines.map(l=>{
        const py=y(l.price), sp=timeSpan(l.start,l.end);
        if(py<priceTop || py>volBase || !sp) return null;
        const be=l.kind==="breakeven";
        return <path key={l.key} pointerEvents="none" d={`M${sp.x0} ${py}H${sp.x1}`} stroke={l.color} strokeDasharray={l.dash||undefined} opacity={be?1:.55}><title>{l.strategy ? `${l.strategy}: ${l.label}` : l.label}</title></path>;
      })}
      {entries.map(i=>{ const b=visible[i]; return b && <circle key={"entry"+i} pointerEvents="none" cx={x(i)} cy={y(b.open)} r="3.5" fill={C.entry} stroke={C.bg} strokeWidth="2"><title>Entry</title></circle>; })}
      {signals.filter(s=>s.index>=start && s.index<end).map(s=>{
        const i=s.index-start, b=visible[i], isUp=s.direction==="up";
        const py=isUp?y(b.low)+6:y(b.high)-20;
        return <g key={"sig"+s.index} pointerEvents="none"><title>{isUp?"EMA cross up":"EMA cross down"}</title>
          <rect x={x(i)-8} y={py} width="16" height="14" rx="2" fill={isUp?up:down}/>
          <text x={x(i)} y={py+11} textAnchor="middle" style={{fill:isUp?C.ink:C.inkDown,fontWeight:700}}>{isUp?"B":"S"}</text></g>;
      })}
      </g>
      {alerts.map(a=>{
        const py=y(a.value);
        if(py<6 || py>volBase) return null;
        return <g key={"al"+a.id} pointerEvents="none" opacity={a.active?1:.45}><path d={`M0 ${py}H${axisX}`} stroke={C.alert} strokeDasharray="6 4"/>
          <text x={axisX-8} y={py-5} textAnchor="end" style={{fill:C.alert}}>Alert {a.condition.replace("_"," ")} {a.value.toFixed(2)}</text>
          {tag(py, C.alert, a.value.toFixed(2), "#2a1a00")}</g>;
      })}
      {showPosition && (()=> {
        const py=y(position.avg), pnl=(lastBar.close-position.avg)*position.qty;
        if(py<6 || py>volBase) return null;
        return <g pointerEvents="none"><path d={`M0 ${py}H${axisX}`} stroke={C.entry} strokeDasharray="5 4"/>
          <rect x="10" y={py-20} width="150" height="17" rx="2" fill={C.entry}/>
          <text x="16" y={py-8} style={{fill:"#0b0f14",fontWeight:600}}>{position.qty>0?"Long":"Short"} {Math.abs(position.qty)} · {money(pnl)}</text>
          {tag(py, C.entry, position.avg.toFixed(2), "#0b0f14")}</g>;
      })()}
      {(()=> {
        const pos=y(lastBar.close), isUp=lastBar.close>=lastBar.open, color=isUp?up:down;
        const countdown = S.countdown && live && intervalMs ? <Countdown endsAt={Math.min(lastBar.time+intervalMs, nextSessionClose(lastBar.time) ?? Infinity)} intervalMs={intervalMs} x={priceLabelX} y={pos+axisPx(17)} color={ink(color)} fontSize={axisPx(10)}/> : null;
        return pos>=6 && pos<=volBase && <g>{S.lastLine && <path d={`M0 ${pos}H${axisX}`} stroke={color} strokeDasharray="2 3" opacity=".6"/>}
          {tag(pos, color, sc.label(lastBar.close), ink(color), countdown)}</g>;
      })()}
      {overlayTags.map(t=>{ const filled=t.kind==="breakeven";
        return <g key={"tag"+t.key} pointerEvents="none"><title>{t.strategy ? `${t.strategy}: ${t.label}` : t.label}</title>
          <path d={`M${axisX-axisPx(4)} ${t.y}H${axisX}`} stroke={t.color}/>
          <rect x={axisX} y={t.ty-axisPx(9)} width={axisW} height={axisPx(18)} fill={filled?t.color:C.tag}/>
          {!filled && <rect x={axisX} y={t.ty-axisPx(9)} width="2" height={axisPx(18)} fill={t.color}/>}
          <text className="cx-axis-label" x={priceLabelX} y={t.ty+labelOffset} style={{fill:filled?"#1a1000":"#a1a1aa",fontWeight:filled?600:400}}>{tagText(t, sc.label)}</text></g>; })}
      {pnlValues && <g pointerEvents="none" aria-label="Strategy P&L today">
        <path d={`M0 ${pnlTop}H${size.width}`} stroke="#1c232d"/>
        <path d={`M0 ${py2(0)}H${axisX}`} stroke="#6e6e78" strokeDasharray="2 3" opacity=".6"/>
        {(()=>{ const z=py2(0), id="pnlclip-"+String(paneId).replace(/[^\w-]/g,"");
          const segs=segments(pnlValues,start,end,x,py2);
          const area=pts=>{ const p=pts.split(" "); return `M${p[0].split(",")[0]} ${z}L${p.join("L")}L${p.at(-1).split(",")[0]} ${z}Z`; };
          return <><clipPath id={id+"-up"}><rect x="0" y={pnlTop} width={axisX} height={Math.max(0,z-pnlTop)}/></clipPath>
            <clipPath id={id+"-dn"}><rect x="0" y={z} width={axisX} height={Math.max(0,pnlTop+pnlH-z)}/></clipPath>
            {segs.map((pts,k)=><g key={"pnla"+k}><path d={area(pts)} fill={up} opacity=".1" clipPath={`url(#${id}-up)`}/><path d={area(pts)} fill={down} opacity=".1" clipPath={`url(#${id}-dn)`}/></g>)}
            {segs.map((pts,k)=><polyline key={"pnl"+k} points={pts} fill="none" stroke="#b4b4bc" strokeWidth="1.25"/>)}</>; })()}
        <text x="10" y={pnlTop+14} style={{fill:"#8b8b94"}}>P&L today · {pnlSource.name}</text>
        {otherPnl.map((o,n)=>{ const v=o.values.slice(start,end).findLast(Number.isFinite);
          return <g key={"pnlo"+o.s.key}>{segments(o.values,start,end,x,py2).map((pts,k)=><polyline key={k} points={pts} fill="none" stroke={o.color} strokeWidth="1.25"/>)}
            <text x="10" y={pnlTop+14+(n+1)*14} style={{fill:o.color}}>{o.s.name}{v!=null ? " · "+money(v) : ""}</text></g>; })}
        {(()=>{ const i=pnlValues.slice(start,end).findLastIndex(Number.isFinite); if(i<0) return null; const v=pnlValues[start+i], c=v>0?up:v<0?down:"#a1a1aa", py=py2(v);
          return <><circle cx={x(i)} cy={py} r="2.5" fill={c}/>
            {Math.abs(py-py2(0))>=axisPx(13) && <text className="cx-axis-label" x={priceLabelX} y={py2(0)+labelOffset}>0</text>}
            <text className="cx-axis-label" x={priceLabelX} y={py+labelOffset} style={{fill:c,fontWeight:600}}>{(v<0?"−":v>0?"+":"")+Math.abs(v).toFixed(2)}</text></>; })()}
      </g>}
      {rsiValues && <g>
        <path d={`M0 ${rsiTop}H${size.width}`} stroke="#1c232d"/>
        <rect x="0" y={ry(70)} width={axisX} height={ry(30)-ry(70)} fill={rsiStudy.color||C.rsi} opacity=".06"/>
        {[70,30].map(v=><g key={v}><path d={`M0 ${ry(v)}H${axisX}`} stroke="#2a3340" strokeDasharray="4 4"/><text className="cx-axis-label" x={priceLabelX} y={ry(v)+labelOffset}>{v}</text></g>)}
        {segments(rsiValues,start,end,x,ry).map((pts,k)=><polyline key={"rsi"+k} points={pts} fill="none" stroke={rsiStudy.color||C.rsi} strokeWidth={rsiStudy.width||1.4}/>)}
        <text x="10" y={rsiTop+16} style={{fill:"#9aa7b6"}}>RSI {rsiStudy.period||14}</text>
        {rsiNow!=null && <><text x={58} y={rsiTop+16} style={{fill:rsiStudy.color||C.rsi,fontWeight:600}}>{rsiNow.toFixed(1)}</text>
          {(rsiNow>=70 || rsiNow<=30) && <text x={92} y={rsiTop+16} style={{fill:"#f5b84a"}}>{rsiNow>=70?"Overbought":"Oversold"}</text>}
          <rect x={axisX} y={ry(rsiNow)-axisPx(9)} width={axisW} height={axisPx(18)} fill={rsiStudy.color||C.rsi}/><text className="cx-axis-label" x={priceLabelX} y={ry(rsiNow)+labelOffset} style={{fill:"#140a24",fontWeight:600}}>{rsiNow.toFixed(1)}</text></>}
      </g>}
      {ticks.filter(i=>!entries.some(e=>Math.abs(x(e)-x(i))<axisPx(48))).map(i=><text className="cx-axis-label" key={i} x={x(i)} textAnchor="middle" y={timeLabelY}>{label(visible[i])}</text>)}
      {entries.map(i=>visible[i] && <text className="cx-axis-label" key={"entryT"+i} x={limit(x(i),axisPx(30),axisX-axisPx(30))} textAnchor="middle" y={timeLabelY} style={{fill:C.entry}}>Entry {label(visible[i])}</text>)}

      {hover!==null && tool==="Crosshair" && cursorY<volBase && <><path d={`M0 ${cursorY}H${axisX}`} stroke={C.cross} strokeDasharray="3 3"/>{tag(cursorY, C.tag, sc.label(hoverPrice), "#e6edf3")}</>}
      {hover!==null && tool==="Crosshair" && <path d={`M${x(hover)} 0V${plotBottom}`} stroke={C.cross} strokeDasharray="3 3"/>}
      {hover===null && syncIndex!==null && syncIndex>=0 && syncIndex<visible.length && <path d={`M${x(syncIndex)} 0V${plotBottom}`} stroke={C.cross} strokeDasharray="3 3" opacity=".8"/>}
      {visible[hover] && <g pointerEvents="none">
        <rect x={badgeLeft} y={plotBottom+2} width={badgeWidth} height={axisH-4} rx="3" fill={C.tag}/>
        <text className="cx-axis-label" x={badgeLeft+badgeWidth/2} y={timeLabelY} textAnchor="middle" style={{fill:"#e6edf3"}}>{hoverLabel}</text>
      </g>}
      <Drawings {...drawingProps} {...{pane,tool,bars,start,length,x,y,axisX}} height={volBase} invert={sc.invert}/>
      <rect data-axis="price" x={axisX} y="0" width={axisW} height={plotBottom} fill="transparent" style={{cursor:"ns-resize"}}><title>Drag up or down to scale prices</title></rect>
      <rect data-axis="time" x="0" y={plotBottom} width={axisX} height={axisH} fill="transparent" style={{cursor:"ew-resize"}}><title>Drag left or right to change candle spacing</title></rect>
    </svg>
    <div className="cx-scale-modes" role="group" aria-label="Price scale">
      {[["auto","A","Auto scale"],["log","L","Logarithmic scale"],["percent","%","Percent scale"]].map(([m,t,title])=><button key={m} title={title} aria-label={title} aria-pressed={S.scale===m} onClick={()=>onSettings({scale:m})}>{t}</button>)}
    </div>
    <div className={"cx-nav"+(nearBottom?" show":"")} role="toolbar" aria-label="Chart navigation" style={{bottom:size.height-plotBottom+10}} onPointerEnter={()=>setNearBottom(true)}>
      <button aria-label="Zoom out (overlay)" title="Zoom out" disabled={length>=Math.min(400,total)} onClick={()=>zoom(1.25,.5)}>−</button>
      <button aria-label="Zoom in (overlay)" title="Zoom in" disabled={length<=Math.min(10,total)} onClick={()=>zoom(.8,.5)}>+</button>
      <span className="cx-nav-sep"/>
      <button aria-label="Scroll back" title="Scroll back" disabled={offset>=total-length} onClick={()=>scroll(1)}>‹</button>
      <button aria-label="Scroll forward" title="Scroll forward" disabled={offset<=minOffset} onClick={()=>scroll(-1)}>›</button>
      <button aria-label="Reset view" title="Reset view (Alt R)" onClick={resetView}>↺</button>
    </div>
    {offset>0 && <button className="cx-latest" style={{bottom:size.height-plotBottom+10}} onClick={()=>setView(v=>({...v,offset:0}))}>Go to latest »</button>}
    {S.dataWindow!=="off" && (S.dataWindow==="pinned" || hover!==null) && (()=>{
      const pinned=S.dataWindow==="pinned", w=214;
      const left=pinned ? axisX-w-8 : (cursorX+18+w > axisX ? cursorX-18-w : cursorX+18);
      const top=pinned ? 8 : limit(cursorY+16, 8, Math.max(8, plotBottom-230));
      const v=s=>s.lines.map(l=>l.values[start+shown]).filter(Number.isFinite).map(n=>n.toFixed(2)).join(" · ")||"—";
      return <div className={"cx-datawin"+(pinned?" pinned":"")} style={{left:Math.max(4,left),top,width:w}}>
        <div className="cx-dw-head"><b>{hoverLabel}</b>{pinned && <button aria-label="Unpin data window" title="Unpin (follow the crosshair)" onClick={()=>onSettings({dataWindow:"follow"})}>📌</button>}</div>
        <dl>{[["Open",selected.open],["High",selected.high],["Low",selected.low],["Close",selected.close]].map(([k,n])=><div key={k}><dt>{k}</dt><dd className={selected.close>=selected.open?"up":"down"}>{n.toFixed(2)}</dd></div>)}
          <div><dt>Change</dt><dd className={change>=0?"up":"down"}>{change==null?"—":(change>=0?"+":"")+(change/prevClose*100).toFixed(2)+"%"}</dd></div>
          <div><dt>Volume</dt><dd title={volumeNote}>{Math.round(selected.volume).toLocaleString()}</dd></div></dl>
        {(series.length>0 || rsiNow!=null) && <ul>{series.map(s=><li key={s.id}><span><i style={{background:s.color}}/>{studyLabel(s)}</span><b style={{color:s.color}}>{v(s)}</b></li>)}
          {rsiNow!=null && <li><span><i style={{background:rsiStudy.color||C.rsi}}/>RSI {rsiStudy.period||14}</span><b style={{color:rsiStudy.color||C.rsi}}>{rsiNow.toFixed(1)}</b></li>}</ul>}
      </div>;
    })()}
    </div>
    <div className="cx-foot"><span>{selected.session} · ET</span><button title="Restore latest candles and fit price scale" onClick={resetView}>Reset view</button>
      <button className="cx-touch-scroll" aria-label="Scroll back" disabled={offset>=total-length} onClick={()=>scroll(1)}>‹</button>
      <button className="cx-touch-scroll" aria-label="Scroll forward" disabled={offset<=minOffset} onClick={()=>scroll(-1)}>›</button>
      <button aria-label="Zoom out" title="Zoom out" disabled={length>=Math.min(400,total)} onClick={()=>zoom(1.25,.5)}>−</button>
      <button aria-label="Zoom in" title="Zoom in" disabled={length<=Math.min(10,total)} onClick={()=>zoom(.8,.5)}>+</button></div></>;
}
