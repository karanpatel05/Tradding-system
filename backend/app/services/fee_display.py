"""Fees for display (Positions and Performance): read-only, from the strategies' own
same-day estimates and the next-day true-up (strategy_fee_actuals, ADR-0012). No new
fee formula.

The one rule: ``fees`` is rounded to cents first, and ``gross = round(net + fees, 2)``
from the EXISTING net figure, so ``gross - fees == net`` to the cent. Gross is never
computed on its own. ``fees_status`` is "estimated" until the true-up books the day,
then "actual"; a period is "estimated" if any priced day in it is. Unknown is None.
"""
from __future__ import annotations

from app.qqq_keys import QQQ_KEYS


def cents(x) -> float | None:
    return None if x is None else round(float(x), 2)


def gross(net, fees) -> float | None:
    if net is None or fees is None:
        return None
    return round(float(net) + float(fees), 2)


# Stores that book the session's fees into its net only when the day's realized_pnl
# is set (CODE REVIEWER #231). QQQ: _book_fill_fees adds to data.fees at each fill, but
# the legs take their share only at their final close, so an open spread's net holds
# none of them yet. The iron fly's live net (_fly_realized) subtracts fly.fees at once.
FEES_BOOKED_AT_CLOSE = frozenset(QQQ_KEYS)


def session_estimate(s: dict) -> float | None:
    """The fees INSIDE a session row's net: the iron fly's ``fees`` column; the QQQ
    spread's ``data.fees`` once its realized_pnl is set, else 0.0 (none booked into
    the net yet), and 0.0 when the row has no fee figure (a skipped day, a row from
    before ADR-0012), matching QQQ's booked_fees. None only for a row carrying no
    fee field at all (a store with no fee bookkeeping)."""
    if s.get("fees") is not None and not isinstance(s.get("fees"), str):
        return cents(s["fees"])
    if "data" in s:
        if s.get("realized_pnl") is None:
            return 0.0
        return cents((s.get("data") or {}).get("fees") or 0.0)
    return None


def day_fees(key: str, day: str, estimate: float | None,
             ups: dict[tuple[str, str], dict]) -> tuple[float | None, str]:
    """(fees, status) for one strategy-day: Alpaca's actual once booked, else the
    estimate (the figure that day's net was booked with)."""
    up = ups.get((key, day))
    if up is not None:
        return cents(up["actual"]), "actual"
    return estimate, "estimated"


def rollup(rows: list[dict]) -> dict:
    """{fees, fees_status} over priced day rows (each with fees / fees_status). An
    empty period: 0.0 and "estimated" (as an empty journal day)."""
    priced = [r for r in rows if r.get("pnl") is not None]
    if any(r.get("fees") is None for r in priced):
        fees = None
    else:
        fees = round(sum((float(r["fees"]) for r in priced), 0.0), 2)   # 0.0, never int 0
    status = ("actual" if priced and all(r.get("fees_status") == "actual" for r in priced)
              else "estimated")
    return {"fees": fees, "fees_status": status}


async def add_session_fees(strat, view: dict) -> dict:
    """The /sessions view with each row's fees: ``fees`` = the session's own same-day
    estimate (the figure its ``realized_pnl`` was booked with), ``fees_status``
    "estimated", ``gross_pnl`` = realized_pnl + fees. Once Alpaca's actual has booked,
    also ``fees_actual`` and ``realized_pnl_actual`` (= realized + estimate - actual,
    the figure /pnl shows). Never fails the view."""
    import logging

    from app.services.fee_reconciler import trueups
    log = logging.getLogger("trading.fee_display")
    try:
        ups = await trueups(strat.key)
    except Exception:  # noqa: BLE001
        log.warning("Fee true-ups unavailable for %s", strat.key, exc_info=True)
        ups = {}
    from datetime import date as _date
    for row in view.get("sessions") or []:
        d = str(row.get("session_date") or "")[:10]
        net = row.get("realized_pnl")
        if strat.key in FEES_BOOKED_AT_CLOSE and net is None:
            est = 0.0                              # none inside the net yet
        elif isinstance(row.get("fees"), (int, float)):
            est = cents(row["fees"])               # the row's own column (the iron fly)
        else:
            try:
                est = cents(await strat.booked_fees(_date.fromisoformat(d))) if d else None
            except Exception:  # noqa: BLE001
                log.warning("Booked fees unavailable for %s %s", strat.key, d,
                            exc_info=True)
                est = None
        row.update(fees=est, fees_status="estimated", gross_pnl=gross(net, est))
        up = ups.get((strat.key, d))
        if up is not None and net is not None:
            row.update(fees_actual=cents(up["actual"]),
                       realized_pnl_actual=round(net + up["estimated"] - up["actual"], 2))
    return view


def _is_option(symbol: str) -> bool:
    from app.broker.orders import parse_occ
    return parse_occ(symbol) is not None


def fees_to_close(strat, positions: list[dict] | None) -> float | None:
    """The fees to close what is open, by the strategy's OWN booking rule: 0.0 when
    nothing is open or the strategy holds to expiry (QQQ hold_to_expiry; XSP's
    cash-settled fly, whose stops are contingent orders); else its fees_per_contract
    for each open option contract (one closing fill each). None when unknown: shares
    are open (their sale fees aren't modelled) or the strategy books no rate."""
    if positions is None:
        return None
    if not positions:
        return 0.0
    if any(not _is_option(p["symbol"]) for p in positions):
        return None
    p = getattr(strat, "params", None)
    if getattr(p, "hold_to_expiry", False) or getattr(p, "close_before_settlement", None) is False:
        return 0.0
    rate = getattr(p, "fees_per_contract", None)
    if rate is None:
        return None
    return round(float(rate) * sum(abs(float(x["quantity"] or 0)) for x in positions), 2)


async def fees_in_net(strat, day) -> float | None:
    """The fees already inside ``strat``'s net for ``day``: its booked estimate, except
    0.0 for a store that books them at the close (FEES_BOOKED_AT_CLOSE) while the
    day's realized_pnl isn't set. None when unknown."""
    try:
        if strat.key in FEES_BOOKED_AT_CLOSE:
            sess = await strat.session_today(day)
            if not sess or sess.get("realized_pnl") is None:
                return 0.0
        return cents(await strat.booked_fees(day))
    except Exception:  # noqa: BLE001 - fees are display only
        return None


async def add_live_fees(strat, snap: dict | None, today) -> dict | None:
    """A live-positions snapshot with today's fees: ``fees`` (the strategy's booked
    same-day estimate), ``fees_status`` "estimated" (the true-up books the next day),
    ``gross_realized`` = realized_pnl + fees and ``fees_to_close_est``."""
    if snap is None:
        return None
    fees = await fees_in_net(strat, today)
    return {**snap, "fees": fees, "fees_status": "estimated",
            "gross_realized": gross(snap.get("realized_pnl"), fees),
            "fees_to_close_est": fees_to_close(strat, snap.get("positions"))}
