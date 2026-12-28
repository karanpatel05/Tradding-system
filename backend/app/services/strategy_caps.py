"""The live caps, editable from the dashboard (ADR-0025).

The saved cap is a ``strategy_caps`` row; ``account_mode.strategy_cap()`` reads a mirror
of the table, refreshed at startup, at every entry sizing and on every save (so a save
from another process, e.g. an observer, still reaches the trader without a restart).
Every change writes a ``settings_audit`` row in the same transaction, a journal line and
an alert. A change never touches an open position or an entry already sized.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import select

from app import qqq_keys
from app.broker import account_mode
from app.qqq_keys import QQQ_BOTH, QQQ_KEYS

logger = logging.getLogger(__name__)

UNIT = {"xsp_iron_fly": ("fly", "flies"),
        **{k: ("spread", "spreads") for k in (*QQQ_KEYS, QQQ_BOTH)}}
_LABEL = {"xsp_iron_fly": "XSP fly", "qqq_credit_spread": "QQQ spread"}
_lock = asyncio.Lock()
_table_ready = False


class CapConflict(Exception):
    def __init__(self, current: int | None):
        super().__init__("the cap changed meanwhile")
        self.current = current


def label(key: str) -> str:
    if key == QQQ_BOTH:
        return "Both QQQ spreads'"
    if key in _LABEL:
        return _LABEL[key]
    from app.strategies.registry import get_strategy
    strat = get_strategy(key)
    return strat.name if strat is not None else key


def in_force(key: str, rows: dict[str, int] | None = None) -> int | None:
    """The cap in force. The limit for both QQQ spreads: the saved one, None when it was never
    saved (it then follows main's cap, services/qqq_pair)."""
    if key == QQQ_BOTH:
        from app.services.qqq_pair import saved_limit
        return saved_limit(account_mode.db_caps() if rows is None else rows)
    return account_mode.strategy_cap(key, saved=rows)


async def _ensure_tables() -> None:
    """An observer (e.g. a refused live start) runs no migrations: create the two tables
    if missing, so a cap can still be saved (ADR-0025: allowed in observer mode)."""
    global _table_ready
    if _table_ready:
        return
    from app.db.base import engine
    from app.db.models import SettingsAudit, StrategyCap

    def create(conn):
        StrategyCap.__table__.create(conn, checkfirst=True)
        SettingsAudit.__table__.create(conn, checkfirst=True)
    async with engine.begin() as conn:
        await conn.run_sync(create)
    _table_ready = True


async def refresh() -> dict[str, int] | None:
    """Mirror the table into account_mode. On a read error the last good copy stays
    (never loaded: None, so live mode sizes nothing)."""
    from app.auth.session import monitor_request
    from app.db.base import SessionLocal
    from app.db.models import StrategyCap
    read_only = monitor_request.get()       # the monitor token: read, never write
    try:
        if not read_only:
            await _ensure_tables()
        async with SessionLocal() as db:
            rows = (await db.execute(select(StrategyCap))).scalars().all()
        caps = {r.key: int(r.cap) for r in rows
                if r.key in (*account_mode.CAP_KEYS, QQQ_BOTH)}
    except Exception:  # noqa: BLE001
        logger.exception("Reading the live caps failed; keeping the last good copy")
        return account_mode.db_caps()
    if not read_only:
        account_mode.set_db_caps(caps)
    return caps


def _today_et():
    from app.services.strategy_summary import today_et
    return today_et()


def _now_et() -> datetime:
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York"))


async def _waits_today(key: str) -> bool:
    """A QQQ spread's day has begun and has sent nothing yet, with the market still open."""
    from app.db.base import SessionLocal
    from app.db.models import QqqSpreadSession as S
    from app.services import market
    now = _now_et()
    close = market.regular_session_close(now.date())
    if close is None or now >= close:
        return False
    async with SessionLocal() as db:
        return (await db.execute(select(S.status).where(
            S.strategy_key == key, S.session_date == now.date()))).scalar() == "pending"


async def applies(key: str) -> str:
    """"today's entry" when a change would still size today's entry, else "next entry".
    The limit for both QQQ spreads sizes the ones after main."""
    if key == QQQ_BOTH:
        for k in qqq_keys.QQQ_KEYS[1:]:
            # Its gate reads this limit only when its own wait is over, so also after it was sized.
            if await applies(k) == "today's entry" or await _waits_today(k):
                return "today's entry"
        return "next entry"
    from app.services import market
    now = _now_et()
    day = now.date()
    close = market.regular_session_close(day)       # half days close early
    if close is None or now >= close:
        return "next entry"
    if account_mode.entry_sized_on(key) == day:
        return "next entry"
    from app.db.base import SessionLocal
    from app.db.models import IronFlySession, QqqSpreadSession
    model, before = ((IronFlySession, {"waiting"}) if key == "xsp_iron_fly"
                     else (QqqSpreadSession, {"pending"}))
    async with SessionLocal() as db:
        row = (await db.execute(select(model).where(
            model.strategy_key == key, model.session_date == day))).scalars().first()
    if row is None:
        return "today's entry"
    if row.status in before and not (getattr(row, "data", None) or {}).get("entry_waiting"):
        return "today's entry"
    return "next entry"


async def history(key: str, limit: int = 50) -> list[dict]:
    from app.auth.session import monitor_request
    from app.db.base import SessionLocal
    from app.db.models import SettingsAudit
    read_only = monitor_request.get()
    if not read_only:
        await _ensure_tables()
    try:
        async with SessionLocal() as db:
            rows = (await db.execute(
                select(SettingsAudit).where(SettingsAudit.setting == f"cap.{key}")
                .order_by(SettingsAudit.at.desc(), SettingsAudit.id.desc()).limit(limit)
            )).scalars().all()
    except Exception:  # noqa: BLE001 - the monitor creates no table: none yet, no history
        if not read_only:
            raise
        return []
    return [{"at": iso_utc(r.at), "old": r.old, "new": r.new,
             "fund_units": r.fund_units, "source": r.source} for r in rows]


def iso_utc(dt: datetime | None) -> str | None:
    """ISO time with its UTC offset: SQLite hands stored times back without a zone."""
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


def describe(key: str, cap: int | None) -> str:
    if cap is None:
        return "no cap"
    if cap == 0:
        return "0 (no new entries)"
    one, many = UNIT[key]
    return f"{cap} {one if cap == 1 else many} a day"


async def set_cap(key: str, cap: int, expected: int | None, *, session: str, client: str,
                  fund_units: int | None) -> tuple[int | None, int]:
    """Save a live cap: (old, new). Raises CapConflict when ``expected`` is not the
    current effective cap. The cap row and its audit row are one transaction."""
    from app.db.base import SessionLocal
    from app.db.models import SettingsAudit, StrategyCap
    async with _lock:
        await _ensure_tables()
        await refresh()
        old = in_force(key)
        if expected != old:
            raise CapConflict(old)
        had_row = key in (account_mode.db_caps() or {})
        # The stored number can be higher than the one in force (qqq_keys.QQQ_MOST).
        stored = (account_mode.db_caps() or {}).get(key)
        if cap == old and (stored is None or stored == cap):
            return old, cap                   # nothing changes: no row, audit or alert
        if had_row and key in (*QQQ_KEYS, QQQ_BOTH) and account_mode.is_live():
            old = stored                      # what is replaced, for the history
        # Atomic in the database, not just in this process (an observer writes the same
        # table): a conditional UPDATE of the row we saw, or an INSERT only one writer can
        # win. The audit row is in the same transaction.
        from sqlalchemy import update
        from sqlalchemy.exc import IntegrityError
        now = datetime.now(timezone.utc)
        try:
            async with SessionLocal() as db:
                if had_row:
                    done = (await db.execute(
                        update(StrategyCap)
                        .where(StrategyCap.key == key, StrategyCap.cap == stored)
                        .values(cap=cap, updated_at=now))).rowcount == 1
                else:
                    db.add(StrategyCap(key=key, cap=cap, updated_at=now))
                    await db.flush()          # IntegrityError if another writer won
                    done = True
                if not done:
                    await db.rollback()
                    raise CapConflict(await _current(key))
                db.add(SettingsAudit(at=now, setting=f"cap.{key}", old=old, new=cap,
                                     fund_units=fund_units, session=session[:16],
                                     client=client[:64], source="dashboard"))
                await db.commit()
        except IntegrityError as exc:
            current = await _current(key)
            if current == expected and (had_row or key not in (account_mode.db_caps() or {})):
                # Not another writer's change: a real failure (e.g. the audit insert)
                logger.error("Saving the %s cap failed: %s", key, type(exc).__name__)
                raise
            logger.warning("Saving the %s cap lost a race to another writer (now %s)",
                           key, current)
            raise CapConflict(current) from None
        await refresh()
    message = (f"{label(key)} cap {old if old is not None else 'none'} → {cap} a day "
               f"(dashboard; applies at the next sizing, open positions unchanged)")
    logger.warning("Live cap changed: %s", message)
    from app.services.journal import log_event
    await log_event(message, category="action", level="warning", strategy_key=key,
                    data={"setting": f"cap.{key}", "old": old, "new": cap,
                          "fund_units": fund_units})
    try:
        from app.services.alerts import send_alert
        await asyncio.wait_for(send_alert("strategy_cap", message,
                                          {"strategy": key, "old": old, "new": cap}),
                               timeout=10)
    except Exception:  # noqa: BLE001
        logger.exception("Cap change alert failed")
    return old, cap


async def _current(key: str) -> int | None:
    await refresh()
    return in_force(key)


def reset_state() -> None:
    """Tests."""
    global _table_ready
    _table_ready = False
