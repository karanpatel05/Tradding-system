"""How range-edge's real prices compare with the backtest's (ADR-0032 section 5).

The live app records quotes, one file a day (strategies/qqq_range_edge/record.py). After the
close, the Backtests evening job calls ``update``: it adds what the backtest uses, the last
trade of the 10:30 minute from Alpaca's market data, and writes the summary the dashboard
reads. To print the whole table by hand:

    ../.venv/bin/python -m scripts.range_edge_report <folder with the day files>

The prices are real: they don't belong in the public repository.

Files in the folder: the app's ``2026-12-28.json`` day files, only read here; ``trades.json``,
the trade prices; ``summary.json``. Importing this loads no part of the app."""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

from scripts.comparison_rules import ET, MINUTE, occ

GOOD, STOP = 0.02, 0.03                 # dollars: the average shortfall's two marks
MIN_CREDIT, MIN_DAYS = 0.02, 10
MOMENT = ("10:30:45", "10:31:00")       # see same_moment
ASK_AGAIN = timedelta(days=7)           # a day without a trade at 10:30 is asked for this long
TRADES, SUMMARY = "trades.json", "summary.json"
SAVED = ("recorded", "days", "no_credit_days", "shortfall", "last_day")   # the dashboard's fields


# --- files ---------------------------------------------------------------------------------
def _write(path: Path, data: dict) -> None:
    """Replaced in one step, and only when it changes."""
    text = json.dumps(data, indent=1, sort_keys=True) + "\n"
    if path.exists() and path.read_text() == text:
        return
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def recorded(folder: Path, through: date | None = None) -> tuple[list[dict], Exception | None]:
    """The app's day files in order, up to a day, and the first error of any that can't be
    read (left out)."""
    days, failed = [], None
    for p in sorted(folder.glob("????-??-??.json")):
        if through is not None and p.stem > through.isoformat():
            break
        try:
            days.append(json.loads(p.read_text()))
        except (OSError, ValueError) as exc:
            failed = failed or exc
    return days, failed


def _trades(folder: Path) -> dict:
    path = folder / TRADES
    return json.loads(path.read_text()) if path.exists() else {}


# --- the backtest's price --------------------------------------------------------------------
def _pairs(day: dict) -> dict[str, tuple[float, float]]:
    return {"edge": (day["strikes"]["short"], day["strikes"]["long"]),
            "main": (day["main"]["short"], day["main"]["long"])}


def trade_credits(alpaca, day: dict) -> dict[str, float | None]:
    """The backtest's 10:30 credit (comparison_rules._spread) for range-edge's strikes and the
    main spread's. None when a leg didn't trade in the 10:30 minute itself (the backtest then
    takes a neighbouring minute, which isn't the same moment as the live quote), or when the
    two prices don't fit together (the research leaves such a day out too)."""
    from scripts.daily_backtest import historical_bars
    d = date.fromisoformat(day["day"])
    entry = datetime.combine(d, time(10, 30), ET)
    names = {who: [occ("QQQ", d, day["right"], k) for k in pair]
             for who, pair in _pairs(day).items()}
    got = historical_bars(
        alpaca, "/v1beta1/options/bars", symbols=",".join(sorted({n for p in names.values() for n in p})),
        timeframe="1Min", start=(entry - 2 * MINUTE).isoformat(), end=(entry + 2 * MINUTE).isoformat(),
        limit=10000, sort="asc")
    last = {s: b["c"] for s, rows in got.items() for b in rows
            if datetime.fromisoformat(b["t"].replace("Z", "+00:00")) == entry}
    out = {}
    for who, pair in names.items():
        sold, bought = (last.get(s) for s in pair)
        credit = None if sold is None or bought is None else round(sold - bought, 2)
        out[who] = credit if credit is not None and 0 <= credit < 1 else None      # $1 wide
    return out


# --- the numbers ---------------------------------------------------------------------------------
def _usable(day: dict, who: str, since: str, until: str) -> list[float]:
    """The usable natural credits between two times, in order. The app writes one a second."""
    return [s[who]["natural"] for s in day.get("entry") or []
            if s[who]["usable"] and since <= s["at"] <= until]


def same_moment(day: dict, who: str) -> float | None:
    """The live credit when the backtest's price was made. The backtest sells at the 10:30
    minute's last trade, so at about 10:31:00: a quote from 10:30:05 would add a minute of
    QQQ's own move to the gap. None without a usable quote in the last 15 seconds."""
    return (_usable(day, who, *MOMENT) or [None])[-1]


def row(day: dict, trades: dict) -> dict:
    """One recorded day with a signal, in numbers. A natural credit of zero or less is a true
    answer, not a missing one: the spread couldn't have been sold. Such a day has no
    shortfall and is counted on its own, always beside the average. ``why``: the one reason
    it is or isn't in the average."""
    s, traded = day["strikes"], trades.get(day["day"]) or {}

    def shortfall(who, have):
        back = traded.get(who)
        return None if have is None or have <= 0 or back is None else round(back - have, 2)
    edge = same_moment(day, "edge")
    gap = shortfall("edge", edge)
    why = (STILL_FILLING if day.get("main_was_entering") and day["main_finished"] > MOMENT[1]
           else NO_ENTRY if not day.get("entry") else NO_QUOTE if edge is None
           else NO_CREDIT if edge <= 0 else COMPARED if gap is not None
           else NO_TRADE if day["day"] in trades else NOT_YET)
    first = (_usable(day, "edge", "00", "99") or [None])[0]
    return {"day": day["day"], "right": day["right"], "short": s["short"], "long": s["long"],
            "distance": s["distance"], "moved": s["moved"], "natural": edge,
            "why": why,
            "by_1031": bool(_usable(day, "edge", "00", MOMENT[1])),
            "backtest": traded.get("edge"), "shortfall": gap,
            "first_shortfall": shortfall("edge", first),        # beside it; never for the marks
            "main_shortfall": shortfall("main", same_moment(day, "main"))}


COMPARED = "compared"
STILL_FILLING = "main spread still filling at 10:31"
NO_ENTRY = "no entry record"
NO_QUOTE = "no usable quote at 10:31"
NO_CREDIT = "no credit to take"
NO_TRADE = "no 10:30 trade"
NOT_YET = "price not looked up yet"
NO_SIGNAL = "no signal from the main spread"
FAILED = "ended before the signal was read"
REASONS = (NO_CREDIT, NO_QUOTE, NO_TRADE, STILL_FILLING, NO_ENTRY, NOT_YET, NO_SIGNAL, FAILED)


def _average(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def summary(rows: list[dict]) -> dict:
    compared = [r for r in rows if r["why"] == COMPARED]
    return {"recorded": len(rows), "days": len(compared),
            "shortfall": _average([r["shortfall"] for r in compared]),
            "no_credit_days": sum(r["why"] == NO_CREDIT for r in rows),
            "last_day": max((r["day"] for r in rows if r["why"] in (COMPARED, NO_CREDIT)),
                            default=None),            # the newest day in either count
            "first_shortfall": _average([r["first_shortfall"] for r in rows
                                         if r["first_shortfall"] is not None]),
            "main_shortfall": _average([r["main_shortfall"] for r in rows
                                        if r["main_shortfall"] is not None]),
            "usable_by_1031": sum(r["by_1031"] for r in rows),
            "priced": sum(r["natural"] is not None for r in rows),
            "enough_credit": sum(r["natural"] is not None and r["natural"] >= MIN_CREDIT for r in rows),
            "moved": sum(r["moved"] > 0 for r in rows)}


def update(alpaca, folder: Path, through: date) -> str:
    """Add the missing trade prices up to ``through`` (the last completed session) and write
    the summary. ``alpaca``: the caller's client for data.alpaca.markets. Returns one line for
    the log. Safe to run twice. A day that fails doesn't hold up the others: they are saved,
    and the first error is raised at the end. No connection at all ends the run at once."""
    folder = Path(folder)
    files, failed = recorded(folder, through) if folder.is_dir() else ([], None)
    days = [d for d in files if d.get("strikes")]
    if not days and failed is None:
        return "range-edge record: no days yet"
    import httpx
    trades, new = _trades(folder), 0
    try:
        for d in days:
            have = trades.get(d["day"])
            if have and (None not in have.values()
                         or date.fromisoformat(d["day"]) < through - ASK_AGAIN):
                continue
            try:
                got = trade_credits(alpaca, d)
            except httpx.TransportError:
                raise
            except Exception as exc:  # noqa: BLE001 - raised below, after the other days
                failed = failed or exc
                continue
            trades[d["day"]], new = got, new + (got != have)
    finally:
        if trades:
            _write(folder / TRADES, trades)
    s = summary([row(d, trades) for d in days])
    _write(folder / SUMMARY, {"format": 1, **{k: s[k] for k in SAVED}})
    if failed is not None:
        raise failed
    return f"range-edge record: {len(days)} days, {new} updated"


# --- by hand ---------------------------------------------------------------------------------------
def verdict(s: dict) -> str:
    if s["days"] < MIN_DAYS:
        return f"Too early to judge: {s['days']} of at least {MIN_DAYS} days."
    if s["shortfall"] <= GOOD:
        return "Within 2 cents on average: good."
    if s["shortfall"] > STOP:
        return "More than 3 cents on average: a reason not to switch it on."
    return "Between 2 and 3 cents on average: record 10 more days."


def _cents(v: float | None) -> str:
    return "-" if v is None else f"{v * 100:.1f}c"


def report(days: list[dict], trades: dict) -> str:
    rows = [row(d, trades) for d in days if d.get("strikes")]
    lines = ["All at 10:31:00, when the backtest's price was made; 'first' is at the first quote.",
             "day         strikes      dist  moved  natural  backtest  shortfall   first  main's"]
    for r in rows:
        lines.append(f"{r['day']}  {r['right']} {r['short']:g}/{r['long']:g}  {r['distance']:>4}  "
                     f"{r['moved']:>5}  {_cents(r['natural']):>7}  {_cents(r['backtest']):>8}  "
                     f"{_cents(r['shortfall']):>9}  {_cents(r['first_shortfall']):>6}  "
                     f"{_cents(r['main_shortfall']):>6}"
                     + ("" if r["why"] == COMPARED else f"  {r['why']}"))
    s = summary(rows)
    left_out = [r["why"] for r in rows] + [
        NO_SIGNAL if d.get("state") == "no signal" else FAILED for d in days if not d.get("strikes")]
    lines += ["", f"Average shortfall: {_cents(s['shortfall'])} over {s['days']} of {len(days)} "
              f"recorded days. Not in the average:",
              *(f"  {left_out.count(why):>3}  {why}" for why in REASONS),
              f"The main spread's average shortfall: {_cents(s['main_shortfall'])}",
              f"Only to compare, at the first quote after 10:30: {_cents(s['first_shortfall'])} "
              f"(includes a minute of QQQ's own move)",
              f"Usable quotes by 10:31: {s['usable_by_1031']} of {s['recorded']} days",
              f"Credit of at least 2 cents: {s['enough_credit']} of {s['priced']} days with a quote at 10:31 "
              f"(the aim: 9 in 10)",
              f"Moved out: {s['moved']} days",
              "Days without the check before the close: "
              f"{sum(d.get('no_check') == 'entering' for d in days)} main spread still entering, "
              f"{sum(d.get('no_check') == 'not running' for d in days)} app not running then",
              verdict(s)]
    errors = [d["day"] for d in days if d.get("state") == "error"]
    return "\n".join(lines + ([f"Ended early by an error: {', '.join(errors)}"] if errors else []))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("folder", type=Path)
    folder = ap.parse_args(argv).folder
    days, failed = recorded(folder)
    if failed is not None:
        print(f"A day file can't be read ({type(failed).__name__})", file=sys.stderr)
    if not days:
        print(f"No day files in {folder}", file=sys.stderr)
        return 1
    print(report(days, _trades(folder)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
