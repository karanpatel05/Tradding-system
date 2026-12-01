// Pure chart calculations shared by the chart panes and the right-hand details.
// Bars are {time, session, open, high, low, close, volume, value} oldest first.

const etDate = new Intl.DateTimeFormat("en-CA", {
  timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit",
});

// Trading session (New York calendar date) a bar belongs to.
export const sessionOf = time => etDate.format(new Date(time));

// Normalize feed candles into chart bars: add the session and the price*volume
// sum the VWAP study accumulates.
export function normalizeBars(raw, feed) {
  return raw.map(b => {
    // DXLink uses midnight UTC to identify a daily candle's trading date.
    const time = feed === "1d" && b.time % 86400000 === 0
      ? dailyStart(new Date(b.time).toISOString().slice(0, 10)) : b.time;
    return { time, session: sessionOf(time),
      open: b.open, high: b.high, low: b.low, close: b.close, volume: b.volume || 0,
      value: (b.high + b.low + b.close) / 3 * (b.volume || 0) };
  });
}

// Intraday buckets follow the 09:30 New York open. An hourly candle starts on
// the half-hour in both EST and EDT, even if some of its 15m candles are missing.
function intradayStart(time, minutes) {
  const width = minutes * 60000;
  const offset = minutes === 60 ? 30 * 60000 : 0;
  return Math.floor((time - offset) / width) * width + offset;
}

// Merge 15m history into the same 30m or hourly buckets used for trades.
export function aggregate(bars, factor) {
  if (factor <= 1) return bars;
  const out = [];
  for (const bar of bars) {
    const time = intradayStart(bar.time, factor * 15);
    const last = out.at(-1);
    if (!last || last.time !== time || last.session !== bar.session) {
      out.push({ ...bar, time });
    } else {
      last.high = Math.max(last.high, bar.high);
      last.low = Math.min(last.low, bar.low);
      last.close = bar.close;
      last.volume += bar.volume;
      last.value += bar.value;
    }
  }
  return out;
}

const minutesByInterval = { "1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60 };

export function barIndexAt(bars, time) {
  let lo = 0, hi = bars.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (bars[mid].time <= time) lo = mid + 1;
    else hi = mid;
  }
  return lo - 1;
}

// A null end time follows the latest candle. Panning stores a timestamp so
// incoming candles and history backfills leave the viewed time range in place.
export function chartWindow(bars, view) {
  const length = Math.min(bars.length, Math.max(10, view.length));
  const offset = view.endTime == null
    ? -(view.futureSlots || 0)
    : bars.length - barIndexAt(bars, view.endTime) - 1;
  return { length, ...viewWindow(bars.length, length, offset) };
}

export function clampPriceScale(scale) {
  return Math.max(0.08, Math.min(16, scale));
}

// Use the change in whole candle slots for both axes, including at the zoom limits.
export function zoomChartView(total, from, factor, anchor) {
  const length = Math.min(total, 400, Math.max(10, Math.round(from.length * factor)));
  const offset = from.offset + (from.length - length) * (1 - anchor);
  return { length, offset, scale: clampPriceScale(from.scale * length / from.length) };
}

function dailyStart(session) {
  // New York midnight falls at either 04:00 or 05:00 UTC.
  const summerMidnight = Date.parse(session + "T04:00:00Z");
  const midnight = sessionOf(summerMidnight) === session ? summerMidnight : summerMidnight + 3600000;
  return midnight + (9 * 60 + 30) * 60000;
}

// Fold every print before painting. One array copy per batch, plus one new
// object per changed bar; REST history and earlier React state stay immutable.
export function applyTradeTicks(bars, ticks, interval, pendingVolume = new Map()) {
  let out = bars;
  let bar;
  for (const { time, barTime = time, price, size, updatesPrice } of ticks) {
    if (!Number.isFinite(time) || time <= 0 || !Number.isFinite(price) || price <= 0) continue;
    const tail = out.at(-1);
    const session = interval === "1D" ? sessionOf(barTime) : null;
    let bucket = interval === "1D"
      ? (tail?.session === session ? tail.time : dailyStart(session))
      : intradayStart(barTime, minutesByInterval[interval]);
    let index = out.length - 1;
    if (tail && bucket < tail.time) {
      // A late print can still change an earlier candle's range and volume.
      index = out.findLastIndex(b => interval === "1D" ? b.session <= session : b.time <= bucket);
      if (interval === "1D" && out[index]?.session === session) bucket = out[index].time;
    }
    const last = out[index];
    const newBar = !last || bucket > last.time;
    const shares = Number.isFinite(size) && size > 0 ? size : 0;
    const pending = pendingVolume.get(bucket);
    if (newBar && updatesPrice === false) {
      pendingVolume.set(bucket, { volume: (pending?.volume ?? 0) + shares,
        value: (pending?.value ?? 0) + price * shares });
      continue;
    }
    if (out === bars) out = bars.slice();
    if (newBar) {
      bar = { time: bucket, session: session ?? sessionOf(bucket), open: price,
        high: price, low: price, close: price, volume: 0, value: 0, firstTradeTime: time };
      out.splice(index + 1, 0, bar);
    } else if (last !== bar) {
      bar = { ...last };
      out[index] = bar;
    }
    if (updatesPrice !== false) {
      bar.high = Math.max(bar.high, price);
      bar.low = Math.min(bar.low, price);
      if (time < bar.firstTradeTime) {
        bar.firstTradeTime = time;
        bar.open = price;
      }
      if (time >= (bar.lastTradeTime ?? 0) && (newBar || last === tail || bar.lastTradeTime != null)) {
        bar.lastTradeTime = time;
        bar.close = price;
      }
    }
    bar.volume += shares + (pending?.volume ?? 0);
    bar.value += price * shares + (pending?.value ?? 0);
    if (pending) pendingVolume.delete(bucket);
    bar.hasTrades = true;
  }
  return out;
}

// A history request may return after several trades. Completed feed candles
// are authoritative. Keep newer candles and reconcile the overlapping
// candle without adding the same trades to its reported volume a second time.
export function reconcileHistory(history, liveBars, interval, keepTradeClose = true, pendingVolume = new Map()) {
  const head = history.at(-1);
  if (!head) return liveBars;
  const out = history.slice();
  // Some buckets may have received only volume-eligible prints. Once history
  // supplies the bar, reconcile its volume without creating a synthetic price.
  for (const [time, pending] of pendingVolume) {
    if (time > head.time) continue;
    const i = out.findIndex(b => b.time === time);
    if (i >= 0 && pending.volume > out[i].volume) {
      out[i] = { ...out[i], volume: pending.volume, value: pending.value, hasTrades: true };
    }
    pendingVolume.delete(time);
  }
  for (const bar of liveBars) {
    const same = interval === "1D" ? bar.session === head.session : bar.time === head.time;
    if (same && bar.hasTrades) {
      const useLocalVolume = bar.volume >= head.volume;
      out[out.length - 1] = { ...head, high: Math.max(head.high, bar.high),
        low: Math.min(head.low, bar.low), close: keepTradeClose && bar.lastTradeTime != null ? bar.close : head.close,
        volume: Math.max(head.volume, bar.volume), value: useLocalVolume ? bar.value : head.value,
        lastTradeTime: bar.lastTradeTime, hasTrades: true };
    } else if (!same && bar.time > head.time) {
      out.push(bar);
    }
  }
  return out;
}

export function ema(values, period) {
  let e;
  const k = 2 / (period + 1);
  return values.map(v => (e = e === undefined ? v : e + k * (v - e)));
}

// Wilder RSI. The first `period` values are null (not enough history).
export function rsi(values, period = 14) {
  const out = values.map(() => null);
  if (values.length <= period) return out;
  let gain = 0, loss = 0;
  for (let i = 1; i <= period; i++) {
    const d = values[i] - values[i - 1];
    gain += Math.max(d, 0);
    loss += Math.max(-d, 0);
  }
  gain /= period;
  loss /= period;
  const value = () => (loss === 0 ? 100 : 100 - 100 / (1 + gain / loss));
  out[period] = value();
  for (let i = period + 1; i < values.length; i++) {
    const d = values[i] - values[i - 1];
    gain = (gain * (period - 1) + Math.max(d, 0)) / period;
    loss = (loss * (period - 1) + Math.max(-d, 0)) / period;
    out[i] = value();
  }
  return out;
}

// Indices where the fast line crosses the slow line: "up" (fast moves above) or "down".
export function crossovers(fast, slow) {
  const out = [];
  for (let i = 1; i < fast.length; i++) {
    const before = fast[i - 1] - slow[i - 1], now = fast[i] - slow[i];
    if (before <= 0 && now > 0) out.push({ index: i, direction: "up" });
    else if (before >= 0 && now < 0) out.push({ index: i, direction: "down" });
  }
  return out;
}

// Price series a study reads: close, open, high, low, hl2 or hlc3.
export function sourceValues(bars, source = "close") {
  switch (source) {
    case "open": return bars.map(b => b.open);
    case "high": return bars.map(b => b.high);
    case "low": return bars.map(b => b.low);
    case "hl2": return bars.map(b => (b.high + b.low) / 2);
    case "hlc3": return bars.map(b => (b.high + b.low + b.close) / 3);
    default: return bars.map(b => b.close);
  }
}

// Simple moving average; null until `period` values exist.
export function sma(values, period) {
  let sum = 0;
  return values.map((v, i) => {
    sum += v;
    if (i >= period) sum -= values[i - period];
    return i >= period - 1 ? sum / period : null;
  });
}

// Bollinger Bands: SMA middle and +/- mult population standard deviations.
export function bollinger(values, period = 20, mult = 2) {
  const mid = sma(values, period);
  const upper = [], lower = [];
  values.forEach((_, i) => {
    if (mid[i] === null) { upper.push(null); lower.push(null); return; }
    let sq = 0;
    for (let j = i - period + 1; j <= i; j++) sq += (values[j] - mid[i]) ** 2;
    const sd = Math.sqrt(sq / period);
    upper.push(mid[i] + mult * sd);
    lower.push(mid[i] - mult * sd);
  });
  return { mid, upper, lower };
}

// Donchian channel: highest high and lowest low of the last `period` bars.
export function donchian(bars, period = 20) {
  const upper = [], lower = [], mid = [];
  bars.forEach((_, i) => {
    if (i < period - 1) { upper.push(null); lower.push(null); mid.push(null); return; }
    let hi = -Infinity, lo = Infinity;
    for (let j = i - period + 1; j <= i; j++) { hi = Math.max(hi, bars[j].high); lo = Math.min(lo, bars[j].low); }
    upper.push(hi); lower.push(lo); mid.push((hi + lo) / 2);
  });
  return { upper, lower, mid };
}

// Heikin Ashi candles, used only for drawing; real prices stay everywhere else.
export function heikinAshi(bars) {
  const out = [];
  bars.forEach((b, i) => {
    const close = (b.open + b.high + b.low + b.close) / 4;
    const open = i === 0 ? (b.open + b.close) / 2 : (out[i - 1].open + out[i - 1].close) / 2;
    out.push({ ...b, open, close, high: Math.max(b.high, open, close), low: Math.min(b.low, open, close) });
  });
  return out;
}

export function axisFontSize(width, height, fullscreen) {
  const size = Math.min(16, 8 + Math.min(width / 200, height / 120));
  // Fullscreen can leave the viewport unchanged when the browser is already maximized.
  return Math.max(11, Math.round(fullscreen ? size * 1.125 : size));
}

// One price<->pixel mapping shared by candles, studies, drawings, crosshair,
// context menu and alert lines. mode: "auto" (linear), "log", or "percent"
// (linear, labelled as % change from `base`).
export function makeScale({ low, high, top, height, mode = "auto", base }) {
  const log = mode === "log" && low > 0;
  const f = log ? Math.log : v => v;
  const inv = log ? Math.exp : v => v;
  const lo = f(low), hi = f(high), span = hi - lo || 1;
  const y = p => top + height * (hi - f(p)) / span;
  const invert = dy => inv(hi - (dy - top) * span / height);
  const label = p => mode === "percent" && base
    ? ((p / base - 1) * 100 >= 0 ? "+" : "") + ((p / base - 1) * 100).toFixed(2) + "%"
    : p.toFixed(2);
  return { y, invert, label, mode: log ? "log" : mode };
}

// Latest session's stats for the details panel: last, change from the prior
// session's close, open, day high/low, volume and VWAP.
export function sessionStats(bars) {
  if (!bars.length) return null;
  const last = bars.at(-1);
  const today = bars.filter(b => b.session === last.session);
  const prior = bars.findLast(b => b.session !== last.session);
  const volume = today.reduce((n, b) => n + b.volume, 0);
  const value = today.reduce((n, b) => n + b.value, 0);
  return {
    last: last.close,
    prevClose: prior?.close ?? null,
    change: prior ? last.close - prior.close : null,
    changePct: prior ? (last.close / prior.close - 1) * 100 : null,
    open: today[0].open,
    high: Math.max(...today.map(b => b.high)),
    low: Math.min(...today.map(b => b.low)),
    volume,
    vwap: volume ? value / volume : null,
  };
}

// Horizontal wheel/trackpad scroll in whole candles. Candles moved follow the distance scrolled
// (pixels ÷ candle width), and the fractional remainder carries to the next event, so a swipe
// made of many small events moves the chart as far as the fingers moved. Positive deltaX scrolls
// toward newer candles. deltaMode 1 = lines (16 px each), 2 = pages (one plot width).
export function wheelBars(carry, deltaX, deltaMode, plotWidth, length) {
  const px = deltaX * (deltaMode === 1 ? 16 : deltaMode === 2 ? plotWidth : 1);
  const total = carry + px * length / Math.max(1, plotWidth);
  const bars = Math.trunc(total + Math.sign(total) * 1e-9);   // absorb float drift (15.9999… → 16)
  return { bars, carry: total - bars };
}

// The visible window of `length` candle slots. `offset` counts candles back from the newest one;
// a negative offset scrolls past it, leaving blank slots on the right for future candles, at most
// half the view (newest candle centred). Returns the clamped offset and bar indices [start, end).
export function viewWindow(total, length, offset) {
  const minOffset = -Math.floor(length / 2);
  const clamped = Math.max(minOffset, Math.min(Math.max(0, total - length), Math.round(offset) || 0));
  const start = Math.max(0, total - clamped - length);
  return { start, end: Math.min(total, total - clamped), offset: clamped, minOffset };
}

// Candle count for a chart width, at a constant ~10 px per candle (80 candles at a normal 800 px
// chart). Used for the opening view so a larger chart shows more history, not wider candles.
const SLOT_PX = 10, MIN_SLOTS = 10, MAX_SLOTS = 400;
export function defaultViewLength(plotWidth) {
  return Math.max(MIN_SLOTS, Math.min(MAX_SLOTS, Math.round(plotWidth / SLOT_PX)));
}

// When the chart's width changes (expand, collapse, window resize), scale the candle count with
// it so candle width stays the same: expanding reveals more candles, collapsing restores them.
export function resizeViewLength(length, fromWidth, toWidth) {
  if (!(fromWidth > 0) || !(toWidth > 0) || fromWidth === toWidth) return length;
  return Math.max(MIN_SLOTS, Math.min(MAX_SLOTS, Math.round(length * toWidth / fromWidth)));
}

// Smallest "nice" step (1, 2, 2.5 or 5 x 10^n) that is at least `raw`, with the decimals it needs.
function niceStep(raw) {
  const pow = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map(m => m * pow).find(s => s >= raw - 1e-12);
  return { step, decimals: Math.max(0, -Math.floor(Math.log10(step)) + (step / pow % 1 ? 1 : 0)) };
}

// Round-number price labels for an axis `heightPx` tall showing [low, high]: the smallest step
// of 1, 2, 2.5 or 5 x 10^n that keeps labels at least `minGapPx` apart, so a taller axis gets
// more (and finer) labels. Steps never go below `minStep` (a cent): finer ones would repeat once
// labels are shown to two decimals. Returns the multiples of that step inside the range, ascending.
export function priceTicks(low, high, heightPx, minGapPx, minStep = 0.01) {
  const span = high - low;
  if (!(span > 0) || !(heightPx > 0)) return [];
  const { step, decimals } = niceStep(Math.max(minStep, span * minGapPx / heightPx));
  const out = [];
  for (let k = Math.ceil(low / step - 1e-9); k * step <= high + 1e-9; k++) out.push(+(k * step).toFixed(decimals + 2));
  return out;
}

// Price labels for a log scale. Wide ranges: evenly spaced on screen (in log space), each
// rounded to a nice price for its own magnitude, so the range is labelled top to bottom instead
// of bunching round linear prices at the top (labels stay at least ~0.6 x `minGapPx` apart).
// Narrow ranges (under 3x): one round linear step.
export function logPriceTicks(low, high, heightPx, minGapPx, minStep = 0.01) {
  if (!(low > 0) || !(high > low) || !(heightPx > 0)) return [];
  const lnLo = Math.log(low), lnHi = Math.log(high), pxPerLn = heightPx / (lnHi - lnLo);
  // Under a 3x range log and linear spacing barely differ: use one round linear step, sized so
  // the most compressed part of the axis (the top) still keeps the gap.
  if (high / low < 3) return priceTicks(low, high, heightPx * (high - low) / (high * (lnHi - lnLo)), minGapPx, minStep);
  const n = Math.max(1, Math.floor(heightPx / minGapPx));
  const dln = (lnHi - lnLo) / n;
  const out = [];
  let lastLn = -Infinity;
  for (let i = 0; i <= n; i++) {
    const target = Math.exp(lnLo + i * dln);
    const { step, decimals } = niceStep(Math.max(minStep, target * (Math.exp(dln) - 1) / 2));   // consistent steps per magnitude
    const p = +(Math.round(target / step) * step).toFixed(decimals + 2);
    if (p < low || p > high) continue;
    if ((Math.log(p) - lastLn) * pxPerLn < minGapPx * 0.6) continue;
    if (out.length && p.toFixed(2) === out[out.length - 1].toFixed(2)) continue;
    out.push(p); lastLn = Math.log(p);
  }
  return out;
}

// Minimum spacing so each axis shows as many labels as fit without touching: price labels need
// about 1.5x the font height; a time label needs its own width (~0.6em per tabular digit) plus
// a small gap. `time(chars)` takes the label length in characters ("14:42" = 5).
export function labelGaps(fontPx) {
  const pad = Math.round(fontPx * 2 / 3);
  return { price: Math.round(fontPx * 1.5), time: chars => Math.ceil(chars * 0.6 * fontPx) + pad };
}

// Label every Nth candle on the time axis so labels are at least `gapPx` apart.
export function timeTickStride(stepPx, gapPx) {
  return Math.max(1, Math.ceil(gapPx / Math.max(1e-6, stepPx)));
}

// Round label steps for intraday time axes, in minutes. timeTickMinutes picks the smallest one
// that keeps labels `gapPx` apart and is a whole number of candles; null means even 4 hours is
// too dense (the caller then labels every Nth candle instead).
const TIME_STEPS_MIN = [1, 2, 5, 10, 15, 30, 60, 120, 240];
export function timeTickMinutes(stepPx, gapPx, intervalMin) {
  const need = timeTickStride(stepPx, gapPx) * intervalMin;
  return TIME_STEPS_MIN.find(m => m >= need && m % intervalMin === 0) ?? null;
}

// Whether a candle starts on a round ET clock time for a `minutes` label step (09:30 counts
// for 30-minute steps; hourly steps label 10:00, 11:00, …).
export function onTimeTick(bar, minutes) {
  const etMinute = 570 + Math.round((bar.time - dailyStart(bar.session)) / 60000);
  return etMinute % minutes === 0;
}
