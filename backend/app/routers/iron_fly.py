"""Session history and operator halt controls for the SPY and XSP iron flies, plus the
saved full XSP backtest (read-only files under the history cache)."""
import json
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.config import get_settings

from app.services.journal import log_event
from app.strategies.registry import get_strategy
from app.strategies.iron_fly import store


def fly_routes(key: str) -> APIRouter:
    routes = APIRouter(prefix=f"/api/strategies/{key}", tags=["strategies"])

    @routes.get("/sessions", name=f"{key}_sessions")
    async def sessions() -> dict:
        return await get_strategy(key).status_view()

    @routes.post("/clear-halt", name=f"{key}_clear_halt")
    async def clear_halt() -> dict:
        cleared = await store.clear_halt(key=key)
        if cleared:
            await log_event("Iron fly strategy halt cleared by operator",
                            category="action", strategy_key=key)
        return {"cleared": cleared}

    return routes


FULL_BT_DIR = "xsp_full_bt"
FULL_BT_SUMMARY = "summary.json"
FULL_BT_DAYS = "xsp_full_backtest_days.csv"
FULL_BT_SCHEMA = 1
FULL_BT_ROOT = "/api/strategies/xsp_iron_fly/full-backtest"


def _full_bt_path(name: str) -> Path:
    return Path(get_settings().history_cache_dir) / FULL_BT_DIR / name


full_backtest = APIRouter(prefix=FULL_BT_ROOT, tags=["strategies"])


@full_backtest.get("", name="xsp_full_backtest")
async def xsp_full_backtest() -> dict:
    """The saved full XSP backtest summary, served as written (schema 1), plus the URL
    of its per-day CSV. 404 until the research run has written it."""
    path = _full_bt_path(FULL_BT_SUMMARY)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="No full XSP backtest has been saved yet")
    try:
        summary = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"Unreadable backtest summary: {exc}") from exc
    if not isinstance(summary, dict) or summary.get("schema") != FULL_BT_SCHEMA:
        raise HTTPException(status_code=422, detail="Unsupported backtest summary schema")
    files = dict(summary.get("files") or {})
    files["days_csv_url"] = f"{FULL_BT_ROOT}/days.csv" if _full_bt_path(FULL_BT_DAYS).is_file() else None
    return {**summary, "files": files}


@full_backtest.get("/days.csv", name="xsp_full_backtest_days")
async def xsp_full_backtest_days() -> FileResponse:
    path = _full_bt_path(FULL_BT_DAYS)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="No per-day backtest file has been saved yet")
    return FileResponse(path, media_type="text/csv", filename=FULL_BT_DAYS)


router = APIRouter()
router.include_router(fly_routes("spy_iron_fly"))
router.include_router(fly_routes("xsp_iron_fly"))
router.include_router(full_backtest)
