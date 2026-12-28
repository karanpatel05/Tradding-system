"""The live caps from the dashboard (ADR-0025): read, change (login plus a real-money
confirm), history. The login guard (ADR-0023) already requires a session and the
Origin check, and refuses both script tokens: none of these is on the monitor list."""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool, StrictInt, ValidationError

from app.broker import account_mode
from app import qqq_keys
from app.qqq_keys import QQQ_BOTH
from app.services import qqq_pair, strategy_caps

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/strategies", tags=["strategies"])


# The storage limit of the cap columns (BIGINT on Postgres, INTEGER on SQLite: both
# 64-bit), not a policy ceiling: the user chose no ceiling (ADR-0025).
INT_MAX = 2 ** 63 - 1


class CapBody(BaseModel):
    cap: StrictInt = Field(ge=0, le=INT_MAX)
    expected_cap: StrictInt | None = Field(default=None, ge=0, le=INT_MAX)
    confirm_real_money: StrictBool = False


async def _body(request: Request, key: str) -> CapBody | JSONResponse:
    """Validated here, not by FastAPI, so a refusal is logged and says what to send."""
    try:
        data = await request.json()
        return CapBody.model_validate(data)
    except (ValueError, ValidationError) as exc:
        logger.info("Cap change for %s refused: invalid body (%s)", key,
                    type(exc).__name__)
        return JSONResponse({"detail": "cap must be a whole number, 0 or more "
                                       "(expected_cap the same; confirm_real_money true "
                                       "or false)"}, status_code=422)


def _key(key: str) -> str:
    if key not in account_mode.CAP_KEYS and not (key == QQQ_BOTH and qqq_pair.listed()):
        raise HTTPException(status_code=404, detail="No cap for this strategy")
    return key


async def _fund_units(key: str) -> int | None:
    if key == QQQ_BOTH:
        return None                           # it isn't a strategy: it has no money
    from app.services import fund_allocation
    try:
        return await fund_allocation.fund_units(key, strategy_caps._today_et())
    except Exception:  # noqa: BLE001 - context only, never blocks a change
        logger.warning("Fund sizing for the cap view failed", exc_info=True)
        return None


def _most(key: str) -> int | None:
    if key == QQQ_BOTH:
        return qqq_pair.most()
    return qqq_keys.QQQ_MOST if key in qqq_keys.QQQ_KEYS else None


async def _view(key: str) -> dict:
    rows = await strategy_caps.refresh()      # read-only for the monitor: no mirror write
    cap = strategy_caps.in_force(key, rows)
    saved = (rows or {}).get(key)
    one, many = strategy_caps.UNIT[key]
    return {**({"pair": await qqq_pair.pair(rows)} if key != "xsp_iron_fly" else {}),
            "key": key, "cap": cap, "unit": f"{many} per day", "mode": account_mode.mode(),
            "source": ("saved" if saved is not None and account_mode.is_live() else
                       "main" if key == QQQ_BOTH else
                       "environment" if account_mode.env_cap(key) is not None else "default"),
            "updated_at": await _updated_at(key) if saved is not None else None,
            "fund_units": await _fund_units(key),
            "applies": await strategy_caps.applies(key)}


async def _updated_at(key: str) -> str | None:
    from app.db.base import SessionLocal
    from app.db.models import StrategyCap
    try:
        async with SessionLocal() as db:
            row = await db.get(StrategyCap, key)
    except Exception:  # noqa: BLE001 - display only (e.g. the monitor before the table)
        logger.warning("Reading the %s cap's update time failed", key)
        return None
    return strategy_caps.iso_utc(row.updated_at) if row else None


@router.get("/{key}/cap")
async def get_cap(key: str) -> dict:
    return await _view(_key(key))


@router.put("/{key}/cap")
async def put_cap(key: str, request: Request):
    key = _key(key)
    body = await _body(request, key)
    if isinstance(body, JSONResponse):
        return body
    if body.confirm_real_money is not True:
        logger.info("Cap change for %s refused: no real-money confirm", key)
        return JSONResponse({"detail": "Confirm the real-money change "
                                       "(confirm_real_money: true)"}, status_code=428)
    if not account_mode.is_live():
        # Paper keeps its environment caps (the table is live-only, ADR-0025).
        logger.info("Cap change for %s refused: paper mode", key)
        return JSONResponse({"detail": "Caps are set from the dashboard in live mode only; "
                                       "paper uses XSP_FLY_MAX_FLIES / "
                                       "QQQ_SPREAD_MAX_SPREADS"}, status_code=400)
    if (most := _most(key)) is not None and body.cap > most:
        logger.info("Cap change for %s refused: %s is more than %s", key, body.cap, most)
        return JSONResponse({"detail": "More than 1 spread needs a fix that isn't live yet"
                             if key != QQQ_BOTH else
                             f"More than {most} spreads for both need a fix that isn't live yet"},
                            status_code=422)
    from app.auth import session as app_login
    sid = request.cookies.get(app_login.COOKIE) or ""
    fund = await _fund_units(key)
    try:
        await strategy_caps.set_cap(
            key, body.cap, body.expected_cap,
            session=app_login._hash_id(sid)[:12] if sid else "",
            client=app_login.client_key(request.scope), fund_units=fund)
    except strategy_caps.CapConflict as exc:
        logger.info("Cap change for %s refused: expected %s, current %s", key,
                    body.expected_cap, exc.current)
        return JSONResponse({"detail": "The cap changed meanwhile: reload and confirm "
                                       "again", "cap": exc.current}, status_code=409)
    return await _view(key)


@router.get("/{key}/cap/history")
async def cap_history(key: str) -> list[dict]:
    return await strategy_caps.history(_key(key))
