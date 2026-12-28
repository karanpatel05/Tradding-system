"""Range-edge's strikes (ADR-0032 section 1). Pure: no clock, no quotes, no database.

Puts sell the first hour's low rounded down, calls its high rounded up, always one dollar
wide. "Distance" is how many strikes that is beyond the main QQQ spread's short strike. The
two never share an option contract, so a distance under two becomes exactly two; the main
spread never moves."""
from __future__ import annotations

import math
from dataclasses import dataclass

STEP = 1.0              # dollars between strikes, and the spread's width
MIN_DISTANCE = 2        # strikes: main's long is one beyond its short
_EPS = 1e-7             # as the main spread rounds (qqq_credit_spread.logic)


@dataclass(frozen=True)
class Strikes:
    short: float
    long: float
    distance: int           # before the rule, in strikes beyond main's short
    own_short: float        # the strikes without the rule
    own_long: float

    @property
    def moved(self) -> int:
        """Strikes the distance rule moved it out by; 0 on most days."""
        return max(0, MIN_DISTANCE - self.distance)


def strikes(right: str, first_hour_high: float, first_hour_low: float,
            main_short: float) -> Strikes:
    """``right``: "P" sells a put spread, "C" a call spread. Raises ValueError on input no
    trading day can give."""
    if right not in ("P", "C"):
        raise ValueError(f"right must be P or C, not {right!r}")
    if not all(math.isfinite(x) and x > 0 for x in (first_hour_high, first_hour_low, main_short)) \
            or first_hour_low > first_hour_high:
        raise ValueError("the first hour's high and low and main's strike must be prices")
    if abs(main_short / STEP - round(main_short / STEP)) > _EPS:
        raise ValueError("main's short strike is not on the strike grid")
    out = -1 if right == "P" else 1                     # the direction away from the price
    own = (math.floor(first_hour_low / STEP + _EPS) if right == "P"
           else math.ceil(first_hour_high / STEP - _EPS)) * STEP
    distance = round((own - main_short) * out / STEP)
    short = own if distance >= MIN_DISTANCE else main_short + out * MIN_DISTANCE * STEP
    if short + out * STEP <= 0:
        raise ValueError("the strikes are not positive")
    return Strikes(short, short + out * STEP, distance, own, own + out * STEP)
