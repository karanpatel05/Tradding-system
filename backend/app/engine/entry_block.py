"""Pause holds a strategy's entries at once, in memory. ``strategy_controls.pause`` sets the block
as its very first act, before anything that can wait or fail; ``orders._transmit_order`` asks for
it with nothing awaited before the request. So from the press on no opening order of that strategy
leaves the app: not the first, not a re-priced one, not a resend. What passed the check before the
press counts as on its way: the worker cancels it when it lands, and Pause's answer names it.

Only a Start lifts the block, never time or a new day. Each Pause also has a number: an order
prepared before a Pause is refused even when a Start came since. A restart forgets both; the saved
status decides then. Closes, protective stops, cancels and share sales are never held."""
from __future__ import annotations

PAUSED = "entries paused by Pause/Stop"
_blocked: set[str] = set()
_numbers: dict[str, int] = {}


def block(key: str) -> None:
    _blocked.add(key)
    _numbers[key] = number(key) + 1


def lift(key: str) -> None:
    _blocked.discard(key)


def blocked(key: str) -> bool:
    return key in _blocked


def number(key: str) -> int:
    """How often this strategy was paused in this process."""
    return _numbers.get(key, 0)


def opens(body: dict, *, closing: bool = False) -> bool:
    """Any leg "to open", or no intent at all and the caller didn't say it closes."""
    intents = [str(x["position_intent"]) for x in [body, *(body.get("legs") or [])]
               if x.get("position_intent")]
    return any(i.endswith("_to_open") for i in intents) if intents else not closing


def refusal(body: dict, *, strategy: str = "", prepared: int | None = None,
            closing: bool = False) -> str | None:
    """Why this order may not go out now, or None. ``prepared``: the strategy's number when the
    order's worker began. An opening order that names no strategy is held while any is."""
    if not opens(body, closing=closing):
        return None
    held = blocked(strategy) if strategy else bool(_blocked)
    if held or (prepared is not None and prepared != number(strategy)):
        return PAUSED
    return None
