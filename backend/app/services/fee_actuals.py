"""Alpaca's actual option fees, split between the app's strategies (ADR-0012).

Alpaca's FEE activities carry no order id or symbol (verified 2026-12-08): ICF/EPI/OCC
are per execution (with an execution_id we can't yet join), ORF/TAF/REG/CAT are one
account-wide row per day. Every type is either index-only or a uniform rate per unit,
so a fee date's actual amounts split exactly from that date's FILL activities:

  ICF, EPI   index option fees            -> the index strategy (XSP) only
  OCC, ORF   per contract                 -> by contracts filled
  TAF        per sold contract            -> by contracts sold
  REG        on sale proceeds             -> by dollars sold
  CAT        per trade                    -> by fills (trades)

Fills are attributed by symbol root (the account is shared): anything else on the
account keeps its share as "unattributed", never pushed onto a strategy. Amounts are
split to the cent with largest remainders, so a row's shares always sum to it.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from app.services.strategy_summary import et_date

UNATTRIBUTED = "unattributed"
ROOT_STRATEGY = {"XSP": "xsp_iron_fly", "QQQ": "qqq_credit_spread", "SPY": "spy_iron_fly"}
INDEX_ONLY = {"ICF", "EPI"}
INDEX_STRATEGIES = {"xsp_iron_fly"}
_BASIS = {"OCC": "contracts", "ORF": "contracts", "TAF": "sold", "REG": "proceeds",
          "CAT": "trades"}
CENT = Decimal("0.01")


def _root(symbol: str) -> str:
    s = (symbol or "").replace(" ", "")
    i = 0
    while i < len(s) and s[i].isalpha():
        i += 1
    return s[:i] if i < len(s) else s


def strategy_of(symbol: str) -> str:
    return ROOT_STRATEGY.get(_root(symbol), UNATTRIBUTED)


def _num(v) -> Decimal:
    try:
        return Decimal(str(v))
    except Exception:  # noqa: BLE001
        return Decimal(0)


def fill_bases(fills: list[dict], day: date) -> dict[str, dict[str, Decimal]]:
    """Per strategy: contracts, contracts sold, sale proceeds and trades filled on
    ``day`` (ET), from FILL activities."""
    out: dict[str, dict[str, Decimal]] = defaultdict(
        lambda: {"contracts": Decimal(0), "sold": Decimal(0), "proceeds": Decimal(0),
                 "trades": Decimal(0)})
    for f in fills:
        if f.get("activity_type") not in (None, "FILL"):
            continue
        when = f.get("transaction_time")
        try:
            at = datetime.fromisoformat(str(when).replace("Z", "+00:00")[:32]) if when else None
        except ValueError:
            at = None
        if at is None or et_date(at) != day:
            continue
        qty = abs(_num(f.get("qty")))
        if qty <= 0:
            continue
        b = out[strategy_of(f.get("symbol") or "")]
        b["contracts"] += qty
        b["trades"] += 1
        if str(f.get("side") or "").startswith("sell"):
            b["sold"] += qty
            b["proceeds"] += qty * abs(_num(f.get("price"))) * 100
    return dict(out)


def _split(amount: Decimal, weights: dict[str, Decimal]) -> dict[str, Decimal]:
    """``amount`` to the cent by ``weights`` (largest remainders); all of it to
    UNATTRIBUTED when nothing weighs."""
    total = sum(weights.values())
    if total <= 0:
        return {UNATTRIBUTED: amount}
    cents = int((amount / CENT).to_integral_value(ROUND_HALF_UP))
    raw = {k: Decimal(cents) * w / total for k, w in weights.items() if w > 0}
    base = {k: int(v) for k, v in raw.items()}
    left = cents - sum(base.values())
    for k in sorted(raw, key=lambda k: (raw[k] - base[k], k), reverse=True)[:max(0, left)]:
        base[k] += 1
    return {k: Decimal(v) * CENT for k, v in base.items() if v}


def allocate(fee: dict, bases: dict[str, dict[str, Decimal]]) -> dict[str, Decimal]:
    """One FEE activity's cost (positive) split between strategies for its fee date."""
    amount = abs(_num(fee.get("net_amount")))
    sub = str(fee.get("activity_sub_type") or "").upper()
    if amount == 0:
        return {}
    if sub in INDEX_ONLY:
        weights = {k: b["contracts"] for k, b in bases.items() if k in INDEX_STRATEGIES}
    elif sub in _BASIS:
        weights = {k: b[_BASIS[sub]] for k, b in bases.items()}
    else:
        return {UNATTRIBUTED: amount}              # an unknown fee type is never guessed
    return _split(amount, weights)


def allocate_day(fees: list[dict], fills: list[dict], day: date) -> dict[str, dict[str, Decimal]]:
    """{fee activity id: {strategy or UNATTRIBUTED: amount}} for ``day``'s FEE rows."""
    bases = fill_bases(fills, day)
    return {str(f["id"]): allocate(f, bases) for f in fees
            if f.get("activity_type") == "FEE" and str(f.get("date") or "") == day.isoformat()}


def totals(allocations: dict[str, dict[str, Decimal]]) -> dict[str, float]:
    """Per strategy (and UNATTRIBUTED): the day's actual fees."""
    out: dict[str, Decimal] = defaultdict(Decimal)
    for split in allocations.values():
        for k, v in split.items():
            out[k] += v
    return {k: float(v) for k, v in out.items()}
