"""The response of ``GET /api/strategies/{key}/risk`` for a strategy that runs its own
risk rules (XSP iron fly, QQQ spread). The generic RiskEngine card (capital allocation,
max positions, portfolio risk %) doesn't describe them: built from a capital allocation
of 0, it showed equity 0 and "halted" on any flat or losing day. This shape keeps the
generic keys the card reads (``equity``, ``realized_today``, ``daily_loss_limit``,
``halted``, ``max_risk``, ``open_positions``), sets the ones that don't apply to None, and
says where each figure comes from. Display only: nothing here gates a trade."""
from __future__ import annotations

_GENERIC_ONLY = ("max_positions", "used_cash", "remaining_cash", "used_risk",
                 "trades_today", "max_trades_per_day")


def own_risk(*, equity: float | None, equity_source: str, equity_basis: str | None,
             halted: bool, halt_reason: str | None, realized_today: float | None,
             daily_loss_limit: float | None, daily_loss_rule: str,
             max_risk: float | None, max_risk_rule: str, open_positions: int,
             **extra) -> dict:
    out = {"source": "strategy", "equity": _r(equity), "equity_source": equity_source,
           "equity_basis": equity_basis,
           # The same figure under an explicit name, with a ready-to-show label.
           "sizing_equity": _r(equity), "sizing_equity_label": _label(equity, equity_basis),
           "halted": bool(halted), "halt_reason": halt_reason,
           "realized_today": _r(realized_today), "daily_loss_limit": _r(daily_loss_limit),
           "daily_loss_rule": daily_loss_rule, "max_risk": _r(max_risk),
           "max_risk_rule": max_risk_rule, "open_positions": int(open_positions),
           **dict.fromkeys(_GENERIC_ONLY), **extra}
    return out


def _label(equity, basis) -> str | None:
    if equity is None:
        return None
    return {"today": "fund · today's 09:30 snapshot",
            "projected": "fund · projected from live equity"}.get(basis, "fund")


def _r(v):
    return round(float(v), 2) if v is not None else None
