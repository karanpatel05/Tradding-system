"""The QQQ spread on the QQQ chart (ADR-0028, #220; the final contract in the team note
architect-chart-overlay-contract-final.md and #221's hooks on BaseStrategy).

Pure functions of today's stored session row and the clock - no broker, no feed, and no
P&L: every figure on the chart comes from ``live_positions`` (the router), never here.

States (QQQ holds to expiry, ADR-0022; the close is the plan's - 13:00 on a half day,
ADR-0027):

- ``no_position`` (``None``): no row today, or nothing held (pending, skipped, missed).
- ``open``: a spread held before the close; the entry order still working with no fill
  yet (no lines until it fills); or a pin day's delivered share lot (``shares_open``:
  its P&L moves with QQQ; no option lines, banner "shares").
- ``expiring``: held at or after the close and not booked yet, overnight after the
  16:04 classification included (the provisional P&L); a day in error still holding
  past the bell too.
- ``settled``: booked (an Alpaca liquidation, a close, the morning expiry booking).

``banner``: "pin" when the day was classified a pin, "shares" for ``shares_open``,
else None.
"""
from __future__ import annotations

from datetime import date, datetime

from app.strategies.qqq_credit_spread import logic as L

BOOKED = ("closed", "settled")


def _signal(row: dict | None) -> dict:
    return ((row or {}).get("data") or {}).get("signal") or {}


def _held(row: dict | None) -> bool:
    """The day holds (or held) a spread: an entry fill was booked."""
    data = (row or {}).get("data") or {}
    return int(data.get("entry_quantity") or 0) > 0 and bool(_signal(row))


def _banner(row: dict) -> str | None:
    if row.get("status") == "shares_open":
        return "shares"
    held = (row.get("data") or {}).get("held_to_expiry") or {}
    return "pin" if held.get("kind") == "pin" else None


def session_state(row: dict | None, now: datetime) -> dict | None:
    """The chart's session for today's row, or None (no position): ``{"state",
    "entry_time", "close_time", "banner", "right", "short_strike", "long_strike",
    "credit", "status", "held"}`` (``held`` False: the entry is working, nothing filled) - the dict ``chart_overlay`` receives. Times are aware."""
    working = bool(row) and row.get("status") == "entering" and not _held(row)
    if not _held(row) and not working:
        return None
    data = row.get("data") or {}
    sig = _signal(row)
    plan = L.session_plan(date.fromisoformat(str(row["session_date"])))
    close_time = plan.close if plan else None
    status = row.get("status")
    if status in BOOKED:
        state = "settled"
    elif status == "shares_open":
        state = "open"
    elif status == "expiry_pending" or (close_time is not None and now >= close_time):
        state = "expiring"
    else:
        state = "open"
    entry = data.get("entry_time")
    return {"state": state, "status": status, "held": not working,
            "entry_time": datetime.fromisoformat(entry) if entry else None,
            "close_time": close_time, "banner": _banner(row),
            "right": str(sig.get("right") or "").upper(),
            "short_strike": sig.get("short_strike"), "long_strike": sig.get("long_strike"),
            "credit": data.get("filled_credit")}


def _fmt(x: float) -> str:
    return f"{x:g}" if float(x) == int(x) else f"{x:.2f}"


def overlay_lines(session: dict | None) -> list[dict]:
    """Short and long strikes and the breakeven (put: short - credit per share; call:
    short + credit). [] with no spread, a bad right, or a share-lot day (no option
    legs left); the breakeven is left out while the credit is unknown."""
    if not session or session.get("status") == "shares_open" or not session.get("held", True):
        return []
    right = session.get("right")
    if right not in ("P", "C") or session.get("short_strike") is None \
            or session.get("long_strike") is None:
        return []
    short, long_ = float(session["short_strike"]), float(session["long_strike"])
    lines = [{"price": short, "kind": "short", "label": f"Short {_fmt(short)} {right}"},
             {"price": long_, "kind": "long", "label": f"Long {_fmt(long_)} {right}"}]
    credit = session.get("credit")
    if credit is not None:
        be = round(short - float(credit) if right == "P" else short + float(credit), 2)
        lines.append({"price": be, "kind": "breakeven", "label": f"Breakeven {be:.2f}"})
    return lines
