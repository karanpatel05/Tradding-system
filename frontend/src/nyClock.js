// New York time for the login screen, from the browser's clock but never its time zone.
// It is only a clock: it doesn't know holidays or half days, so nothing here (or on the
// screen) says whether the market is open.
const format = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", hour: "numeric", minute: "2-digit", hour12: true,
});

const OPEN = 9 * 60 + 30;
const CLOSE = 16 * 60;
const DAY = 24 * 60;
// Where 9:30 am and 4:00 pm sit along the line, in percent.
const LEFT = 12;
const RIGHT = 88;

// { time: "10:42", period: "am", minutes: 642 }
export function newYorkTime(now = new Date()) {
  const part = Object.fromEntries(format.formatToParts(now).map((p) => [p.type, p.value]));
  const period = part.dayPeriod.toLowerCase();
  const minutes = (Number(part.hour) % 12) * 60 + Number(part.minute) + (period === "pm" ? 12 * 60 : 0);
  return { time: `${part.hour}:${part.minute}`, period, minutes };
}

// Minutes after midnight as a place on the line. The hours from 9:30 to 4:00 get most of
// it; the night is squeezed into both ends.
export function placeOnLine(minutes) {
  if (minutes < OPEN) return (minutes / OPEN) * LEFT;
  if (minutes > CLOSE) return RIGHT + ((minutes - CLOSE) / (DAY - CLOSE)) * (100 - RIGHT);
  return LEFT + ((minutes - OPEN) / (CLOSE - OPEN)) * (RIGHT - LEFT);
}

// `wide` marks are left out on a phone.
export const MARKS = [
  { label: "9:30", minutes: OPEN },
  { label: "10:30", minutes: 630, wide: true },
  { label: "11:30", minutes: 690 },
  { label: "12:30", minutes: 750, wide: true },
  { label: "1:30", minutes: 810 },
  { label: "2:30", minutes: 870, wide: true },
  { label: "4:00", minutes: CLOSE },
];
