"""Pure iron-fly math: strike/wing selection, credit, max loss, sizing, stops, settlement.

Everything here is deterministic and side-effect free so it can be unit-tested
exhaustively. Prices are per-share index points; dollar values multiply by
``multiplier`` (100 for XSP).
"""
from __future__ import annotations

import math
from dataclasses import dataclass

EPS = 1e-9

ROLES = ("short_call", "short_put", "long_call", "long_put")
SHORT_ROLES = ("short_call", "short_put")
LONG_ROLES = ("long_call", "long_put")


# --- ticks / quotes -------------------------------------------------------------
def round_to_tick(x: float, tick: float, direction: str = "nearest") -> float:
    n = x / tick
    if direction == "up":
        n = math.ceil(n - EPS)
    elif direction == "down":
        n = math.floor(n + EPS)
    else:
        n = math.floor(n + 0.5)
    return round(n * tick, 10)


def quote_valid(bid: float | None, ask: float | None) -> bool:
    """A usable two-sided option quote: ask > 0, bid >= 0 (far OTM bids can be 0),
    not crossed. No jump/width filtering: a stop must see a real gap."""
    return (bid is not None and ask is not None and ask > 0 and bid >= 0
            and ask >= bid)


def mid(bid: float, ask: float) -> float:
    return (bid + ask) / 2.0


def marketable_limit(side: str, bid: float, ask: float, through: float,
                     tick: float) -> float | None:
    """Limit a few cents through the touch. BUY: ask + through (rounded up).
    SELL: bid - through (rounded down, floored at one tick). None for a SELL with
    no bid (nothing to hit)."""
    if side == "BUY":
        return round_to_tick(ask + through, tick, "up")
    if bid <= 0:
        return None
    return max(tick, round_to_tick(bid - through, tick, "down"))


# --- strike selection -------------------------------------------------------------
def select_body_strike(spot: float, strikes: list[float]) -> float | None:
    """Spot rounded to the nearest listed strike; an exact tie (spot at x.50 with both
    neighbours listed) rounds UP, matching round-half-up to the nearest $1."""
    if not strikes or spot is None or spot <= 0:
        return None
    return min(strikes, key=lambda k: (abs(k - spot), -k))


def select_wings(body: float, width: float, strikes: list[float],
                 put_strikes: list[float] | None = None) -> tuple[float, float] | None:
    """(call_wing, put_wing): the listed strike nearest body+W (strictly above the
    body) and nearest body-W (strictly below). A tie picks the strike closer to the
    body (narrower wing, smaller max loss). None if either side has no strike.
    ``put_strikes`` (default: ``strikes``) lists the strikes with a listed put."""
    above = [k for k in strikes if k > body + EPS]
    below = [k for k in (strikes if put_strikes is None else put_strikes)
             if k < body - EPS]
    if not above or not below:
        return None
    call = min(above, key=lambda k: (abs(k - (body + width)), k))
    put = min(below, key=lambda k: (abs(k - (body - width)), -k))
    return call, put


def build_fly(body: float, call_wing: float, put_wing: float) -> list[dict]:
    """The four legs, role-tagged. Order matters only for display."""
    return [
        {"role": "short_call", "right": "C", "strike": body, "action": "SELL"},
        {"role": "short_put", "right": "P", "strike": body, "action": "SELL"},
        {"role": "long_call", "right": "C", "strike": call_wing, "action": "BUY"},
        {"role": "long_put", "right": "P", "strike": put_wing, "action": "BUY"},
    ]


# --- credit / risk ----------------------------------------------------------------
def combo_credits(quotes: dict[str, tuple[float, float]]) -> tuple[float, float]:
    """(mid_credit, natural_credit) per 1x from {role: (bid, ask)}. Natural = sell
    the shorts at the bid, buy the wings at the ask (the marketable price)."""
    mid_c = (sum(mid(*quotes[r]) for r in SHORT_ROLES)
             - sum(mid(*quotes[r]) for r in LONG_ROLES))
    nat_c = (sum(quotes[r][0] for r in SHORT_ROLES)
             - sum(quotes[r][1] for r in LONG_ROLES))
    return mid_c, nat_c


def net_credit(fills: dict[str, float]) -> float:
    """Body credit minus wing debit, from per-leg fill prices {role: price}."""
    return (fills["short_call"] + fills["short_put"]
            - fills["long_call"] - fills["long_put"])


def wing_widths(body: float, call_wing: float, put_wing: float) -> tuple[float, float]:
    return call_wing - body, body - put_wing


def max_loss_per_fly(call_width: float, put_width: float, credit: float,
                     multiplier: int = 100) -> float:
    """Defined max loss in $ per fly: (widest wing - net credit) x multiplier. With
    asymmetric wings (a substituted strike) only the wider side can be fully lost."""
    return max(0.0, (max(call_width, put_width) - credit) * multiplier)


@dataclass(frozen=True)
class Sizing:
    quantity: int
    reason: str            # "" when quantity >= 1
    by_equity: int
    by_buying_power: int


def flies_by_equity(equity: float, capital_per_fly: float) -> int:
    """Flies this equity sizes before the max-loss and buying-power checks."""
    return max(1, int(math.floor(equity / capital_per_fly + EPS)))


def size_flies(equity: float, max_loss: float, *, capital_per_fly: float,
               max_daily_loss_per_contract: float) -> Sizing:
    """Flies = floor(equity / capital_per_fly), but never below 1 while equity still
    covers one fly's max loss (0 once it does not). Also floored by buying power
    (equity / max loss). No contract ceiling: the daily-loss limit scales with size
    instead, so a fly whose max loss exceeds the per-contract limit is not traded."""
    if max_loss <= 0:
        return Sizing(0, "non-positive max loss (bad quotes)", 0, 0)
    if max_loss > max_daily_loss_per_contract + EPS:
        return Sizing(0, (f"max loss {max_loss:.0f} per fly exceeds "
                          f"max_daily_loss_per_contract {max_daily_loss_per_contract:.0f}"),
                      0, 0)
    by_bp = int(math.floor(equity / max_loss + EPS)) if equity > 0 else 0
    if by_bp == 0:
        return Sizing(0, f"equity {equity:.0f} < one fly's max loss {max_loss:.0f}", 0, 0)
    by_eq = flies_by_equity(equity, capital_per_fly)
    return Sizing(min(by_eq, by_bp), "", by_eq, by_bp)


def size_from_position(position: int, fund: float, max_loss: float, *,
                       max_daily_loss_per_contract: float) -> Sizing:
    """Flies from the day's fund snapshot (``position``), still floored by buying power
    (fund / max loss) and refused when one fly's max loss exceeds the per-contract limit.
    ``by_equity`` records the snapshot position, ``by_buying_power`` the cap."""
    if max_loss <= 0:
        return Sizing(0, "non-positive max loss (bad quotes)", 0, 0)
    if max_loss > max_daily_loss_per_contract + EPS:
        return Sizing(0, (f"max loss {max_loss:.0f} per fly exceeds "
                          f"max_daily_loss_per_contract {max_daily_loss_per_contract:.0f}"),
                      0, 0)
    by_bp = int(math.floor(fund / max_loss + EPS)) if fund > 0 else 0
    if position < 1:
        # The minimum rule sizes any positive fund to 1; 0 here means a fund of $0 or
        # less, or an older snapshot made before that rule.
        return Sizing(0, f"fund snapshot sized 0 flies (fund ${fund:,.2f})", position, by_bp)
    if by_bp == 0:
        return Sizing(0, f"fund {fund:.0f} < one fly's max loss {max_loss:.0f}", position, 0)
    return Sizing(min(position, by_bp), "", position, by_bp)


def entry_credit_ladder(mid_credit: float, *, step: float, max_concession: float,
                        tick: float) -> list[float]:
    """Descending net-credit limits: the mid (rounded down to tick), then one step of
    concession at a time, never giving up more than ``max_concession`` vs the mid."""
    start = round_to_tick(mid_credit, tick, "down")
    floor = mid_credit - max_concession
    out = [start]
    x = start
    while True:
        x = round_to_tick(x - step, tick, "down")
        if x < floor - EPS:
            break
        out.append(x)
    return out


# --- stops ------------------------------------------------------------------------
def stop_level(entry_fill: float, mult: float) -> float:
    return entry_fill * mult


def stop_price(bid: float | None, ask: float | None, trigger: str) -> float | None:
    """The buy-to-close price a stop compares against, or None for an unusable quote."""
    if not quote_valid(bid, ask):
        return None
    return ask if trigger == "ask" else mid(bid, ask)


def stop_check(bid: float | None, ask: float | None, age: float | None, level: float,
               trigger: str = "ask", *, max_age: float, max_spread_abs: float,
               max_spread_pct: float) -> tuple[bool, str]:
    """(past_stop, reason) for one short-leg quote, ignoring quotes a stop must not act on.

    - stale (no receive time, or older than ``max_age``) or one-sided (no bid / bid <= 0,
      no ask, crossed) -> never past the stop;
    - trigger "mark": the mid is compared with the level;
    - trigger "ask": the ask is compared when the spread is sane (<= max(max_spread_abs,
      max_spread_pct x mid)); on a wider quote only the BID counts. A stub offer inflates
      both the ask and the mid (2026-11-25: bid 4.52 / ask 9.99 vs stop 7.875 at 09:46,
      and bid 4.54 / ask 10.00 x 1/2 contracts vs stop 5.70 at 12:08, whose mid 7.27 WAS
      past the stop), but not the bid; a real gap through the stop lifts the bid too.
    A caller must still confirm on a second, later quote before acting."""
    if age is None or age > max_age:
        return False, "stale"
    if bid is None or ask is None or bid <= 0 or ask <= 0 or ask < bid:
        return False, "one-sided"
    m = mid(bid, ask)
    if trigger == "mark":
        return m >= level - EPS, "mark"
    if ask - bid <= max(max_spread_abs, max_spread_pct * m) + EPS:
        return ask >= level - EPS, "ask"
    return bid >= level - EPS, "wide: bid"


def stop_held_reason(bid: float | None, ask: float | None, age: float | None, level: float,
                     trigger: str = "ask", *, max_age: float, max_spread_abs: float,
                     max_spread_pct: float, near_fraction: float = 0.80,
                     underlying_moved: bool = False) -> str | None:
    """Why the stop guard is holding a stop back while the leg MAY be past it, or None.
    Alerting only (it never changes a stop decision): a stale or one-sided quote (the
    stop is blind), or a quote the guard won't act on whose mid or raw ask is at or above
    the stop. None when the quote is sane and below the stop, or when the stop fires."""
    if age is None or age > max_age:
        # DXLink sends a quote only when it changes, so a quiet leg looks stale. Alert only
        # when its last known price was near the stop (>= near_fraction x stop); with no
        # usable last price at all the stop is blind, so alert.
        last = [x for x in (ask, mid(bid, ask) if bid is not None and ask is not None
                            else None) if x is not None and x > 0]
        if not last or max(last) >= near_fraction * level - EPS:
            return "stale quote"
        if underlying_moved:       # its last price is frozen while the index has moved
            return "stale quote while the underlying moved"
        return None
    if bid is None or ask is None or bid <= 0 or ask <= 0 or ask < bid:
        # a worthless far-OTM short quotes 0.00 bid / a few cents: not a risk. Alert only
        # when its offer is near the stop (a stub like 0.00/9.99) or the index has moved.
        if (ask is not None and 0 < ask < near_fraction * level - EPS
                and not underlying_moved):
            return None
        return "one-sided quote"
    past, why = stop_check(bid, ask, age, level, trigger, max_age=max_age,
                           max_spread_abs=max_spread_abs, max_spread_pct=max_spread_pct)
    if past:
        return None
    if mid(bid, ask) >= level - EPS or ask >= level - EPS:
        return f"guard holding ({why}): mid {mid(bid, ask):.2f} / ask {ask:.2f} >= stop"
    return None


def stop_close_limit(bid: float, ask: float, *, through: float, tick: float, attempt: int,
                     cap_abs: float = 0.30, cap_pct: float = 0.10,
                     max_spread_abs: float = 0.50, max_spread_pct: float = 0.25,
                     cap_rounding: str = "up") -> float:
    """Buy-to-close limit for a stop: min(ask + through, base + cap x (attempt + 1)) with
    cap = max(cap_abs, cap_pct x base), rounded up to the tick. base = the mid on a sane
    spread, the BID on a stub-wide one (a stub ask inflates the mid). Each unfilled attempt
    steps the limit up toward the touch, so a stub offer is never paid on the first try.
    ``cap_rounding="down"`` rounds the capped price down to the tick instead, so on a
    coarse tick (XSP's $0.05 from $3.00) the limit never exceeds the cap."""
    full = round_to_tick(ask + through, tick, "up")
    m = mid(bid, ask)
    base = m if ask - bid <= max(max_spread_abs, max_spread_pct * m) + EPS else bid
    capped = round_to_tick(base + max(cap_abs, cap_pct * base) * (attempt + 1), tick,
                           cap_rounding)
    return min(full, capped)


def stop_triggered(bid: float | None, ask: float | None, level: float,
                   trigger: str = "ask") -> bool:
    """True when the short's buy-to-close price is at or above its stop level. A gap
    straight through the level triggers too (and fills worse; that's expected)."""
    p = stop_price(bid, ask, trigger)
    return p is not None and p >= level - EPS


# --- settlement / P&L -------------------------------------------------------------
def intrinsic(right: str, strike: float, settle: float) -> float:
    return max(0.0, settle - strike) if right == "C" else max(0.0, strike - settle)


def option_premium_cash(fills) -> float:
    """Net dollars received from actual fills in standard 100-multiplier contracts."""
    return sum(f["qty"] * f["price"] * 100 * (1 if f["side"] == "SELL" else -1) for f in fills)


def leg_gross_pnl(action: str, entry: float, exit_: float, qty: int,
                  multiplier: int = 100) -> float:
    """$ P&L of one leg before fees. A SELL profits when it is bought back cheaper."""
    sign = -1 if action == "SELL" else 1
    return sign * (exit_ - entry) * qty * multiplier


def fly_settlement_pnl(legs: list[dict], settle: float, qty: int,
                       multiplier: int = 100) -> float:
    """Gross $ P&L if every leg is held to cash settlement. legs need right, strike,
    action and entry_price."""
    return sum(leg_gross_pnl(l["action"], l["entry_price"],
                             intrinsic(l["right"], l["strike"], settle), qty, multiplier)
               for l in legs)


def mark_to_market(legs: list[dict], marks: dict[str, float | None],
                   multiplier: int = 100) -> float | None:
    """Gross $ P&L of the session: realized legs at their exit, open legs at the mark.
    None when an open leg has no mark (unknown is not zero)."""
    total = 0.0
    for l in legs:
        qty = int(l.get("qty") or 0)
        closed = int(l.get("exit_qty") or 0)
        if closed:
            total += leg_gross_pnl(l["action"], l["entry_price"], l["exit_price"],
                                   closed, multiplier)
        open_q = qty - closed
        if open_q > 0:
            m = marks.get(l["role"])
            if m is None:
                return None
            total += leg_gross_pnl(l["action"], l["entry_price"], m, open_q, multiplier)
    return total


def entry_concession(n: int, *, mid_tries: int, step: float, cap: float) -> float:
    """Credit given up below the live mid on entry try ``n`` (0-based): the first
    ``mid_tries`` tries at the mid, then ``step`` more per try up to ``cap``, held there.
    User rule 2026-12-08: 0 x5, 0.01, then 0.02 for the rest of the entry window."""
    if n < mid_tries:
        return 0.0
    return round(min((n - mid_tries + 1) * step, cap), 4)
