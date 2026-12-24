"""Session history and operator halt controls for the XSP iron fly."""
from fastapi import APIRouter

from app.services.journal import log_event
from app.strategies.registry import get_strategy
from app.strategies.iron_fly import store


def fly_routes(key: str) -> APIRouter:
    routes = APIRouter(prefix=f"/api/strategies/{key}", tags=["strategies"])

    @routes.get("/sessions", name=f"{key}_sessions")
    async def sessions() -> dict:
        from app.services.fee_display import add_session_fees
        strat = get_strategy(key)
        return await add_session_fees(strat, await strat.status_view())

    @routes.post("/clear-halt", name=f"{key}_clear_halt")
    async def clear_halt() -> dict:
        cleared = await store.clear_halt(key=key)
        if cleared:
            await log_event("Iron fly strategy halt cleared by operator",
                            category="action", strategy_key=key)
        return {"cleared": cleared}

    return routes


router = APIRouter()
router.include_router(fly_routes("xsp_iron_fly"))
