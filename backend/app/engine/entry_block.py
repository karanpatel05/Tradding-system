"""Pause holds an entry at once (in memory). ``strategy_controls.pause`` sets the block as its
very first act, before anything that can wait or fail; ``orders._transmit_order`` asks for it
with nothing awaited before the request. So once Pause was pressed no opening order of that
strategy leaves the app: not the first, not a re-priced one, not a resend. Closing orders are
never held. Only a Start lifts it. A restart forgets it; the saved status decides then."""
from __future__ import annotations

_blocked: set[str] = set()


def block(key: str) -> None:
    _blocked.add(key)


def lift(key: str) -> None:
    _blocked.discard(key)


def blocked(key: str) -> bool:
    return key in _blocked


def _opens(body: dict) -> bool:
    return any(str(x.get("position_intent") or "").endswith("_to_open")
               for x in [body, *(body.get("legs") or [])])


def refusal(ref: str, body: dict) -> str | None:
    """Why this order may not go out now, or None. ``ref`` begins with its strategy's key."""
    if not _opens(body):
        return None
    if any(ref.startswith(f"{key}-") for key in _blocked):
        return "entries paused by Pause/Stop"
    return None
