"""Alpaca's actual option fees, split between the app's strategies (ADR-0012).

Alpaca's FEE activities carry no order id or symbol (verified 2026-12-08): ICF/EPI/OCC
are per execution (with an execution_id we can't yet join), ORF/TAF/REG/CAT are one
account-wide row per day. Every type is either index-only or a uniform rate per unit,
so a fee date's actual amounts split exactly from that date's FILL activities:

  ICF, EPI   index option fees            -> by index-option contracts (XSP)
  OCC, ORF   per contract                 -> by contracts filled
  TAF        per sold contract            -> by contracts sold
  REG        on sale proceeds             -> by dollars sold
  CAT        per trade                    -> by fills (trades)

Only the app's own fills are attributed (the account is shared): a FILL belongs to a
strategy when its order is one of that strategy's ``tsys-`` tagged orders (or a leg of
one; an app order tagged without a strategy key, such as a kill-switch close, goes to the
strategy whose tagged orders hold that contract), or it is an Alpaca expiration liquidation of an app position (#52), and then only
for the app quantity that close retired, or the user closed the app's QQQ spread with it at
Alpaca and the day is booked that way (``data.hand_close``). Every other fill on the account keeps its share
as "unattributed", never pushed onto a strategy, even on the same symbol root. Amounts
are split to the cent with largest remainders, so a row's shares always sum to it.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from app.broker.alpaca_client import TAG_PREFIX, occ_unpadded
from app.services.strategy_summary import et_date

logger = logging.getLogger("trading.services.fee_actuals")

UNATTRIBUTED = "unattributed"
INDEX_ONLY = {"ICF", "EPI"}
# Cash-settled index option roots: only their fills pay ICF/EPI.
INDEX_ROOTS = {"XSP", "SPX", "SPXW", "NDX", "NDXP", "XND", "RUT", "RUTW", "MRUT", "VIX",
               "VIXW", "OEX", "XEO", "DJX"}
_BASIS = {"OCC": "contracts", "ORF": "contracts", "TAF": "sold", "REG": "proceeds",
          "CAT": "trades"}
CENT = Decimal("0.01")
_credits_logged: set[tuple] = set()


def _root(symbol: str) -> str:
    s = occ_unpadded(symbol or "")
    i = 0
    while i < len(s) and s[i].isalpha():
        i += 1
    return s[:i]


def _strategy_keys() -> set[str]:
    from app.strategies.registry import list_strategies
    return {s.key for s in list_strategies()}


def strategy_of_client_id(client_order_id: str | None) -> str | None:
    """The strategy a ``tsys-`` client id was written for, or None (untagged/unknown)."""
    coid = str(client_order_id or "")
    if not coid.startswith(TAG_PREFIX):
        return None
    ref = coid[len(TAG_PREFIX):]
    # The order store writes the strategy key as the ref's prefix (``new_ref``).
    for key in sorted(_strategy_keys(), key=len, reverse=True):
        if ref.startswith(key + "-"):
            return key
    return None


@dataclass
class FillOwners:
    """Which Alpaca order ids are the app's, per strategy."""
    orders: dict[str, str] = field(default_factory=dict)           # order/leg id -> key
    broker_parent: dict[str, str] = field(default_factory=dict)    # leg/parent id -> close id
    retired: dict[tuple[str, str], float] = field(default_factory=dict)  # (close, sym) -> qty
    symbol_strategy: dict[str, str] = field(default_factory=dict)  # unpadded OCC -> key

    def fresh(self) -> "FillOwners":
        """A copy whose broker-close quantities can be consumed (``shares``)."""
        return FillOwners(self.orders, self.broker_parent, dict(self.retired),
                          self.symbol_strategy)

    def shares(self, fill: dict) -> list[tuple[str, Decimal]]:
        """[(strategy or UNATTRIBUTED, contracts)] for one FILL activity. A broker
        close's remaining retired quantity is consumed as its fills are seen."""
        qty = abs(_num(fill.get("qty")))
        oid = str(fill.get("order_id") or "")
        key = self.orders.get(oid)
        if key:
            return [(key, qty)]
        close = self.broker_parent.get(oid)
        sym = occ_unpadded(fill.get("symbol") or "")
        owner = self.symbol_strategy.get(sym)
        left = Decimal(str(self.retired.get((close, sym), 0.0))) if close else Decimal(0)
        if close and owner and left > 0:
            take = min(qty, left)
            self.retired[(close, sym)] = float(left - take)
            rest = qty - take
            return [(owner, take)] + ([(UNATTRIBUTED, rest)] if rest > 0 else [])
        return [(UNATTRIBUTED, qty)]


def _walk(o: dict):
    yield o
    for leg in o.get("legs") or []:
        yield from _walk(leg)


def fill_owners(app_orders: list[dict], broker_closes: list[dict]) -> FillOwners:
    """Owners from the app's tagged parent orders (children nested) and Alpaca's
    expiration closes seen in the same order history (``ledger.app_orders``)."""
    from app.broker import ledger
    out = FillOwners()
    unkeyed = []
    for o in app_orders:
        key = strategy_of_client_id(o.get("client_order_id"))
        if key is None:
            unkeyed.append(o)
            continue
        for n in _walk(o):
            if n.get("id"):
                out.orders[str(n["id"])] = key
            sym = occ_unpadded(n.get("symbol") or "")
            if sym:
                out.symbol_strategy.setdefault(sym, key)
    # A tagged order written with no strategy key (the kill switch's flatten closes)
    # is still the app's: it belongs to the strategy whose tagged orders hold that symbol.
    for o in unkeyed:
        for n in _walk(o):
            key = out.symbol_strategy.get(occ_unpadded(n.get("symbol") or ""))
            if key and n.get("id"):
                out.orders[str(n["id"])] = key
    for c in broker_closes:
        for n in _walk(c):
            if n.get("id"):
                out.broker_parent[str(n["id"])] = str(c.get("id"))
    ledger._broker_close_reductions(broker_closes, ledger._tagged_fill_events(app_orders),
                                    retired=out.retired)
    return out


async def load_fill_owners() -> FillOwners:
    """Read-only: the app's order history (raises if it can't be read in full)."""
    from app.broker import ledger
    closes: list[dict] = []
    orders = await ledger.app_orders("all", broker_closes=closes)
    owners = fill_owners(orders, closes)
    # The user's own orders that closed the app's spread at Alpaca carry no tag, but the day they
    # ended is booked with them: their fees are that strategy's.
    from app.strategies.qqq_credit_spread import store
    for oid, key in (await store.hand_close_orders()).items():
        owners.orders.setdefault(oid, key)
    return owners


def _num(v) -> Decimal:
    try:
        return Decimal(str(v))
    except Exception:  # noqa: BLE001
        return Decimal(0)


def fill_bases(fills: list[dict], day: date,
               owners: FillOwners) -> dict[str, dict[str, Decimal]]:
    """Per strategy (and UNATTRIBUTED): contracts, contracts sold, sale proceeds and
    trades filled on ``day`` (ET), from FILL activities, attributed by ``owners``."""
    out: dict[str, dict[str, Decimal]] = defaultdict(
        lambda: {"contracts": Decimal(0), "index_contracts": Decimal(0), "sold": Decimal(0),
                 "proceeds": Decimal(0), "trades": Decimal(0)})
    owners = owners.fresh()                    # never consume the caller's quantities
    for f in sorted(fills, key=lambda f: str(f.get("transaction_time") or "")):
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
        sell = str(f.get("side") or "").startswith("sell")
        price = abs(_num(f.get("price")))
        index = _root(f.get("symbol") or "") in INDEX_ROOTS
        for key, part in owners.shares(f):
            b = out[key]
            b["contracts"] += part
            if index:
                b["index_contracts"] += part
            b["trades"] += part / qty           # a split fill's trade is split with it
            if sell:
                b["sold"] += part
                b["proceeds"] += part * price * 100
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
    net = _num(fee.get("net_amount"))
    sub = str(fee.get("activity_sub_type") or "").upper()
    if net == 0:
        return {}
    if net > 0:
        # A credit (a refund or adjustment) is never booked as a cost: not split,
        # logged once for an operator to review.
        if ("credit", fee.get("id")) not in _credits_logged:
            _credits_logged.add(("credit", fee.get("id")))
            logger.warning("Fee activity %s (%s) is a credit of $%s; not booked",
                           fee.get("id"), sub, net)
        return {}
    amount = -net
    if sub in INDEX_ONLY:
        weights = {k: b["index_contracts"] for k, b in bases.items()}
    elif sub in _BASIS:
        weights = {k: b[_BASIS[sub]] for k, b in bases.items()}
    else:
        return {UNATTRIBUTED: amount}              # an unknown fee type is never guessed
    return _split(amount, weights)


def allocate_day(fees: list[dict], fills: list[dict], day: date,
                 owners: FillOwners) -> dict[str, dict[str, Decimal]]:
    """{fee activity id: {strategy or UNATTRIBUTED: amount}} for ``day``'s FEE rows."""
    bases = fill_bases(fills, day, owners)
    return {str(f["id"]): allocate(f, bases) for f in fees
            if f.get("activity_type") == "FEE" and str(f.get("date") or "") == day.isoformat()}


def totals(allocations: dict[str, dict[str, Decimal]]) -> dict[str, float]:
    """Per strategy (and UNATTRIBUTED): the day's actual fees."""
    out: dict[str, Decimal] = defaultdict(Decimal)
    for split in allocations.values():
        for k, v in split.items():
            out[k] += v
    return {k: float(v) for k, v in out.items()}
