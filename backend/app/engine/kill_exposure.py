"""After a Kill: is a short option left open without the long leg that limits its loss?

Kill closes a QQQ spread with two market orders: it sends the short's buy-back first, then
the long's sale, without waiting for the first to fill (kept as it is: the user's decision,
2026-12-26). If only the long fills, the short is left with no protection. This read-only
check says so at once in the kill's reply and as an error alert, and again a minute later.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict

logger = logging.getLogger("trading.kill_exposure")

ALERT_KIND = "kill_naked_short"
CHECK_WAIT = 8.0            # s: the kill's reply never hangs on this read
_RIGHTS = {"C": "call", "P": "put"}


def _working(orders: list[dict], side: str) -> dict[str, int]:
    """Contracts of the app's working single-leg orders on ``side`` not filled yet."""
    from app.broker.alpaca_client import occ_unpadded
    out: dict[str, int] = defaultdict(int)
    for o in orders:
        if o.get("side") == side and o.get("order_class") != "mleg":
            out[occ_unpadded(o.get("symbol") or "")] += (
                int(float(o.get("qty") or 0)) - int(float(o.get("filled_qty") or 0)))
    return out


async def naked_shorts() -> list[str]:
    """One plain line per short option the app still holds with no long of the same root,
    expiry and right beside it. A long that is still being sold doesn't count as
    protection. [] when none. Raises when Alpaca can't be read. Never sends an order."""
    from app.broker.ledger import app_net_positions, app_open_orders, option_past_close
    from app.broker.orders import parse_occ
    net = await app_net_positions()
    groups: dict[tuple, dict[str, int]] = defaultdict(dict)
    for sym, qty in net.items():
        if (occ := parse_occ(sym)) and not option_past_close(sym):
            groups[occ[:3]][sym] = qty
    shorts = {key: legs for key, legs in groups.items() if any(q < 0 for q in legs.values())}
    if not shorts:
        return []
    orders, _ = await app_open_orders()
    selling, buying = _working(orders, "sell"), _working(orders, "buy")
    lines = []
    for (root, _, right), legs in shorts.items():
        longs = sum(q for q in legs.values() if q > 0)
        covered_now = longs >= -sum(q for q in legs.values() if q < 0)
        kept = sum(max(0, q - selling.get(s, 0)) for s, q in legs.items() if q > 0)
        for sym, qty in sorted(legs.items()):
            if qty >= 0:
                continue
            covered = min(-qty, kept)
            kept -= covered
            left = -qty - covered
            if not left:
                continue
            if covered_now and buying.get(sym):
                # Every short still has its long: usually both closes fill within moments.
                lines.append(f"WARNING: both closes are still working for the {root} "
                             f"{_RIGHTS[right]} spread. If the long is sold and the buy-back of "
                             f"the short {sym} x{left} doesn't fill, the short's loss is not "
                             f"limited: watch both at Alpaca now.")
                continue
            state = ("still open without its protection" if not longs else
                     "still open and its protection is being sold" if covered_now else
                     "still open with only part of its protection left")
            todo = (f"Its buy-back is still working: watch it at Alpaca now. If it doesn't fill, "
                    f"cancel it there first, then close the short" if buying.get(sym) else
                    f"No buy-back is working: close it at Alpaca now")
            lines.append(f"DANGER: the short {root} {_RIGHTS[right]} {sym} x{left} is {state}, "
                         f"so its loss is not limited. {todo}.")
    return lines


async def check_and_alert() -> list[str]:
    """``naked_shorts``, alerted at once. Never raises: the kill must go on."""
    try:
        lines = await asyncio.wait_for(naked_shorts(), CHECK_WAIT)
    except Exception as exc:  # noqa: BLE001 - unreadable: the follow-up reports that itself
        logger.warning("Kill: can't check for an unprotected short (%s)", type(exc).__name__)
        return []
    if lines:
        from app.engine.kill_followup import _alert_soon
        logger.error("After the kill switch: %s", " ".join(lines))
        _alert_soon("After the kill switch: " + " ".join(lines), {"lines": lines},
                    kind=ALERT_KIND)
    return lines
