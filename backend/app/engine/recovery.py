"""Deterministic recovery: reconcile broker truth vs local records at startup (and on
demand). Discrepancies generate an operator alert. A clean comparison triggers backfill."""
from __future__ import annotations

import logging

from sqlalchemy import select

from app.broker.alpaca_client import occ_unpadded
from app.db.base import session_scope
from app.db.models import TradeRecord
from app.engine.reconciliation import BrokerUnavailable, fetch_snapshot, reconcile
from app.services.journal import log_event

logger = logging.getLogger("trading.recovery")


async def local_open_positions() -> dict[str, int]:
    """Open trades actually transmitted to Alpaca (simulated ones never reach the broker),
    keyed by unpadded OCC symbol to match the ledger. Options past expiry are dropped,
    exactly as the ledger drops them (a cash-settled leg has no closing order; its
    TradeRecord closes when the strategy books the settlement)."""
    from app.broker.ledger import option_expired
    from app.strategies.iron_fly import store as fly_store
    fly_keys = fly_store.FLY_KEYS
    out: dict[str, int] = {}
    async with session_scope() as s:
        rows = (await s.execute(select(TradeRecord).where(
            TradeRecord.status == "open", TradeRecord.transmitted.is_(True)))).scalars().all()
        for r in rows:
            if r.strategy_key in fly_keys and r.symbol != "SPY":   # option fills come from sessions
                continue
            signed = int(r.quantity) * (1 if (r.side or "").lower() in ("buy", "long") else -1)
            sym = occ_unpadded(r.symbol)
            if option_expired(sym):
                continue
            out[sym] = out.get(sym, 0) + signed
    # Use actual fly session fills for both underlyings. Their leg
    # TradeRecords only exist after the entry completes and keep the entry qty through
    # a partial stop, which would report a false mismatch mid-entry or mid-stop.
    for key in fly_keys:
        for sym, q in (await fly_store.broker_expected_positions(key)).items():
            if not option_expired(sym):
                out[sym] = out.get(sym, 0) + q
    return {k: v for k, v in out.items() if v != 0}


async def run_recovery() -> bool:
    # Paper broker expiration activities can arrive while the service is offline.
    # Record only confirmed outcomes before comparing the overnight holdings.
    from app.strategies.qqq_credit_spread.expiry import reconcile_pending_qqq_expiries
    await reconcile_pending_qqq_expiries()
    # A kill's delivered-share close still pending at a restart: re-arm the open's one-shot.
    from app.engine.kill_share_close import rearm
    await rearm()
    for _ in range(3):
        before = await _settlement_versions()
        try:
            snap = await fetch_snapshot()
            issues = reconcile(snap["positions"], await local_open_positions()).discrepancies + snap["issues"]
            reason = "; ".join(issues)
        except BrokerUnavailable as exc:
            issues, reason = [f"broker unavailable: {exc}"], "broker unavailable: Alpaca"
        if before != await _settlement_versions():
            # A lifecycle or share fill committed during the separate broker and local reads.
            # Retry both sides, including account quantities and any prior lookup error.
            continue
        if issues:
            await _report_discrepancies(reason, issues)
            return False
        for line in snap.get("awaiting") or []:   # QQQ legs flat before expiry posts
            await log_event(f"Recovery: {line}", category="system")
        break
    else:
        reason = "Expiry settlement changed throughout the recovery comparison"
        await _report_discrepancies(reason, [reason])
        return False
    _schedule_backfill()
    await log_event("Recovery clean — READY", category="system")
    return True


async def _settlement_versions() -> tuple:
    """Revisions of every expiry booking that changes the app ledger (QQQ; the removed
    SPY iron fly's are frozen, ADR-0013)."""
    from app.qqq_keys import QQQ_RECORD_KEYS
    from app.strategies.qqq_credit_spread.store import expiry_versions
    return tuple([await expiry_versions(key) for key in QQQ_RECORD_KEYS])


async def _report_discrepancies(reason: str, discrepancies: list[str]) -> None:
    await log_event(f"Recovery reconciliation failed: {'; '.join(discrepancies)}", level="error",
                    category="system")
    from app.services.alerts import send_alert
    await send_alert("reconciliation_failed", reason, {"discrepancies": discrepancies})


def _schedule_backfill() -> None:
    import asyncio

    from app.services.backfill import backfill_active
    asyncio.create_task(backfill_active())
