"""FastAPI application entrypoint.

Boots with zero external infra (SQLite + no OAuth secret) so the auth panel can
always render. Routers are mounted incrementally per build slice.
"""

from __future__ import annotations

import asyncio
import re
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.auth.host_guard import HostGuardMiddleware
from app.auth.login_guard import AppLoginMiddleware
from app.auth.routes import router as auth_router
from app.auth.session_routes import router as session_router
from app.broker.account_mode import CAP_KEYS
from app.config import get_settings
from app.db import init_db
from app.qqq_keys import QQQ_BOTH
from app.routers.chart import router as chart_router
from app.routers.research import router as research_router
from app.routers.dashboard import router as dashboard_router
from app.routers.journal import logs_router, router as journal_router
from app.routers.strategies import router as strategies_router
from app.routers.system import router as system_router
from app.routers.ws import router as ws_router
from app.routers.iron_fly import router as iron_fly_router
from app.routers.allocation import router as allocation_router
from app.routers.qqq_spread import router as qqq_spread_router
from app.routers.strategy_caps import router as strategy_caps_router
from app.strategies.registry import seed_strategy_state

logging.basicConfig(level=logging.INFO)
# The tastytrade SDK logs every DXLink event at DEBUG — with a persistent quote stream
# that's millions of lines (a 443MB err.log by 2026-07-15). Clamp SDK loggers hard.
for _noisy in ("tastytrade", "httpx", "httpx_ws", "websockets"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
logger = logging.getLogger("trading")

settings = get_settings()


def warn_if_open() -> bool:
    """ADR-0023: paper mode with no password stays open, with a warning at startup."""
    from app.auth import session as app_login
    if app_login.auth_required():
        return False
    logger.warning("No app password is set: the dashboard is open to anyone who can "
                   "reach it (paper mode). Set one: python -m scripts.set_password")
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting %s (env=%s)", settings.app_name, settings.environment)
    _slow_callback_logging(settings.asyncio_slow_callback_ms)
    from app.engine import order_arming, trader_lock
    # First: only one backend per database may trade. A second one is an observer.
    await trader_lock.acquire(settings.database_url)
    if not trader_lock.is_observer():
        # The account mode (paper unless ALPACA_ACCOUNT_MODE=live): in live mode the keys,
        # the host, the account and the database stamp must all agree before anything
        # trades; read-only, before any migration touches the database.
        # A failure that can clear by itself is waited out here (ADR-0029 section 4).
        from app.broker import account_mode, alpaca_client
        from app.db.base import engine as db_engine
        from app.engine import startup_retry
        try:
            why = await startup_retry.wait_for_check(
                lambda: account_mode.startup_check(db_engine))
        except (startup_retry.StartupStopped, asyncio.CancelledError):
            try:
                await alpaca_client.aclose()
            except Exception:  # noqa: BLE001 - the lock must still be released
                logger.warning("Closing the Alpaca HTTP client failed", exc_info=True)
            trader_lock.release()               # the next process can take over at once
            raise
        except Exception as exc:  # noqa: BLE001 - never a crash loop: refuse and say why
            logger.exception("Account mode startup check crashed")
            why = f"the account mode check crashed ({type(exc).__name__})"
        account_mode.record_startup_result(why)
        if why is not None:
            await account_mode.refuse_trading(why)
    await _arm_orders()                 # before _trader_services: its tasks may write
    warn_if_open()
    try:
        if trader_lock.is_observer():
            # Read-only: no migrations, seeding, recovery, workers or background writers
            # on the database another backend is trading from.
            logger.error("Observer mode: no strategy workers, no orders, read-only API")
            if not trader_lock.forced():      # the account check already alerted, once
                await _alert_observer_start(trader_lock.health().get("trader_reason", ""))
            from app.release import alert_problem
            await alert_problem()       # a wrong version may be why it can't trade
            yield
            return
        async with _trader_services():
            yield
    finally:
        try:
            await _stop_senders()
        finally:
            # Whatever failed above, and before the lock goes: a successor may trade the
            # moment it is released.
            order_arming.disarm()
            # The shared Alpaca HTTP client (keep-alive pool): closed once nothing uses it.
            from app.broker import alpaca_client
            try:
                await alpaca_client.aclose()
            except Exception:  # noqa: BLE001 - shutdown must still release the lock
                logger.warning("Closing the Alpaca HTTP client failed", exc_info=True)
            finally:
                trader_lock.release()


async def _stop_senders() -> None:
    """Shutdown, while this process still holds the lock: end everything that can still
    write to Alpaca (the background tasks ended with ``_trader_services``). A step that
    fails doesn't skip the next one; the disarm follows whatever happens here."""
    from app.engine import kill_followup, kill_records, kill_share_close, trader_lock
    from app.engine.manager import engine_manager

    async def strategies() -> None:
        from app.strategies.registry import list_strategies
        for strat in list_strategies():
            if hasattr(strat, "shutdown"):
                try:
                    await strat.shutdown()
                except Exception:  # noqa: BLE001 - the others must stop too
                    logger.exception("Stopping %s's own tasks failed", strat.key)

    async def workers() -> None:
        if not trader_lock.is_observer():
            for worker_id in engine_manager.running_workers():
                try:
                    await engine_manager.stop_worker(worker_id)
                except Exception:  # noqa: BLE001 - the others must stop too
                    logger.exception("Stopping worker %s failed", worker_id)
    steps = [("the kill follow-up", kill_followup.shutdown),
             ("the kill's share close", kill_share_close.shutdown),
             ("the kill's record re-check", kill_records.shutdown),
             ("the strategies' own tasks", strategies),
             ("the strategy workers", workers)]
    for what, step in steps:
        try:
            await step()
        except Exception:  # noqa: BLE001 - shutdown must still disarm and release the lock
            logger.exception("Stopping %s failed", what)


async def _arm_orders() -> None:
    """ADR-0029: only the live service may write to Alpaca, once the lock and the account
    check allow it. If the live service itself can't be armed, it is handled exactly like
    a failed account check: an observer (no workers, no orders) and one alert. Any other
    process simply stays unarmed."""
    from app import settings_file
    from app.broker import account_mode
    from app.engine import order_arming, trader_lock
    if trader_lock.is_observer():
        return                                  # already refused, with its own alert
    try:
        why = order_arming.arm()
    except Exception as exc:  # noqa: BLE001 - never a crash loop: refuse and say why
        logger.exception("Arming orders crashed")
        why = f"arming crashed ({type(exc).__name__})"
    if why is not None and settings_file.is_live_service():
        await account_mode.refuse_trading(f"orders could not be armed: {why}")


async def _alert_lock_failure() -> None:
    """The lock file couldn't be taken: this process trades on (fail open, so Kill always
    works), but a second backend on the same database would not be kept out."""
    from app.engine import trader_lock
    from app.services.alerts import send_alert
    if (why := trader_lock.failure()) is None:
        return
    try:
        await asyncio.wait_for(send_alert(
            "trader_lock_failed", f"Trading WITHOUT the single-trader lock: {why}. A second "
            f"backend on this database would not be stopped from trading too.", {}),
            timeout=OBSERVER_ALERT_TIMEOUT)
    except Exception:  # noqa: BLE001 - an alert must never stop startup
        logger.exception("Trader lock failure alert failed")


def _slow_callback_logging(ms: float) -> None:
    """ASYNCIO_SLOW_CALLBACK_MS > 0: asyncio logs (logger "asyncio", WARNING) every
    callback that holds the event loop longer than that, naming it."""
    if not ms or ms <= 0:
        return
    loop = asyncio.get_running_loop()
    loop.set_debug(True)
    loop.slow_callback_duration = ms / 1000.0
    logging.getLogger("asyncio").setLevel(logging.WARNING)
    logger.warning("Slow event-loop callbacks over %.0f ms will be logged (asyncio debug on)", ms)


OBSERVER_ALERT_TIMEOUT = 10.0


async def _alert_observer_start(reason: str) -> None:
    """Once per process start: a backend that came up as an observer places no orders.
    If it is the live service (another process holds the lock), nothing trades until
    someone notices, so say so where the operator looks (the journal and alert
    channels), not only in the log. A single journal row is the only write an observer
    makes; it is not trading state."""
    import os
    from app.services.alerts import send_alert
    from app.broker.account_mode import unfinished_text
    msg = (f"Backend pid {os.getpid()} started as a read-only OBSERVER and places no "
           f"orders: {reason}. If this is the live service, nothing trades until the "
           f"other backend is stopped and this one restarted.{await unfinished_text()}")
    try:
        # Bounded: a hung alert channel must never stall an observer's startup.
        await asyncio.wait_for(send_alert("trader_lock_observer", msg, {"pid": os.getpid()}),
                               timeout=OBSERVER_ALERT_TIMEOUT)
    except Exception:  # noqa: BLE001 - an alert must never stop startup
        logger.exception("Observer-start alert failed")


@asynccontextmanager
async def _trader_services():
    from app import settings_file
    settings_file.clean_leftovers()             # copies a crashed settings save left behind
    await init_db()
    from app.broker import account_mode
    from app.db.base import engine as db_engine
    await account_mode.stamp_db(db_engine)      # records the mode once (app_meta)
    await seed_strategy_state()
    from app.services import strategy_caps
    await strategy_caps.refresh()               # the saved live caps, before any worker
    logger.info("Database initialized")
    from app.release import alert_problem
    await alert_problem()                       # ADR-0030: a wrong or unknown version, once
    logger.info(
        "Orders -> Alpaca %s account (%s). Market data -> Tastytrade OAuth (API tab or "
        "POST /api/auth/connect). App boots without either connection.",
        account_mode.mode(), account_mode.expected_host()
    )
    from app.engine import order_arming
    armed = order_arming.is_armed()
    if armed:
        await _alert_lock_failure()
        await account_mode.alert_leftover_switch()
        await _startup_recovery()
        await _resume_active_workers()
    else:
        logger.warning("No strategy worker or broker task starts: %s", order_arming.block_reason())
    tasks = [asyncio.create_task(run(), name=name) for name, run in _background(armed)]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("Shutting down")


def _background(armed: bool) -> list[tuple]:
    """(name, coroutine function) of every background task. All are kept and cancelled at
    shutdown. An unarmed process (ADR-0029) gets none that belongs to the Alpaca account:
    it doesn't trade it, so it doesn't book, watch or alert about it either."""
    from app.broker import account_mode
    from app.broker.status import refresher
    from app.broker.trade_stream import run_shadow
    from app.services.alpaca_status import alpaca_refresher
    from app.services.calendar_check import run_daily as run_calendar_check
    from app.services.chart_overlay import run_pnl_sampler
    from app.services.fee_reconciler import monitor_fees
    from app.services.fund_allocation import run_snapshot_scheduler
    from app.services.minute_archive import run_minute_archive
    from app.services.trading_calendar import run_horizon_check
    from app.strategies.qqq_credit_spread.expiry import monitor_qqq_expiries
    from app.strategies.qqq_range_edge.record import run as run_range_edge_record
    anywhere = [
        ("tastytrade-status", refresher),
        ("market-minute-archive", run_minute_archive),
        # ADR-0027: alert each weekday morning if the calendar can't see 30 days ahead.
        ("calendar-horizon-check", run_horizon_check),
    ]
    if not armed:
        return anywhere
    return [*anywhere,
            ("alpaca-status", alpaca_refresher),
            # Runs whether or not the QQQ worker does: the runner never books an expiry itself.
            ("qqq-expiry-reconciliation", monitor_qqq_expiries),
            # ADR-0012: next-day true-up of the fee estimates with Alpaca's fees (GET only).
            ("fee-reconciliation", monitor_fees),
            ("fund-snapshot", run_snapshot_scheduler),
            # ADR-0014 step 2: the trade_updates stream in shadow mode (log only).
            ("trade-stream-shadow", run_shadow),
            # Live mode: the account check again each trading morning (09:15); paper: no-op.
            ("account-mode-recheck", account_mode.daily_recheck),
            # ADR-0027: today's session against Alpaca's calendar, at startup and 08:00 ET.
            ("calendar-cross-check", run_calendar_check),
            # ADR-0028: the chart's P&L line, once a minute (live service only).
            ("pnl-sampler", run_pnl_sampler),
            # ADR-0032: range-edge's real prices once a day, read-only. No orders, no Alpaca.
            ("range-edge-price-record", run_range_edge_record)]


async def _startup_recovery() -> None:
    """Check broker records at startup and report errors in the journal."""
    from app.engine import recovery
    from app.services.alerts import send_alert
    try:
        await recovery.run_recovery()
    except Exception as exc:
        logger.exception("Startup broker reconciliation failed")
        await send_alert("reconciliation_failed", f"Startup broker reconciliation failed ({type(exc).__name__})")


async def _resume_active_workers() -> None:
    """Restart workers for strategies whose persisted status was active.

    ``engine_manager`` is in-memory, so without this a server restart leaves a
    strategy showing 'scanning'/'active' in the DB while nothing actually runs.
    """
    from app.db.base import session_scope
    from app.db.models import StrategyState
    from app.engine.manager import engine_manager
    from app.engine.worker import run_strategy
    from app.strategies.registry import list_strategies

    async with session_scope() as session:
        for strat in list_strategies():
            st = await session.get(StrategyState, strat.key)
            if st and (strat.archived and st.status in ("active", "scanning", "paused", "exiting")
                       or strat.managed_exit and st.status == "exiting"):
                # Each managed-exit strategy's own store (the iron fly, QQQ).
                pending = await strat.has_unfinished_session()
                st.status = "exiting" if pending else "stopped"
                await session.commit()
                if pending and not engine_manager.is_running(strat.key):
                    await engine_manager.start_worker(strat.key, strat.manage_existing())
                continue
            if (st and st.status in ("scanning", "active")
                    and strat.ready and not engine_manager.is_running(strat.key)
                    and not strat.resume_block_reason()):
                await engine_manager.start_worker(strat.key, run_strategy(strat))
                logger.info("Resumed worker for %s (persisted status=%s)", strat.key, st.status)


app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def check_browser_origin(request: Request, call_next):
    # Browsers can submit a cross-origin form without a CORS preflight. Check its
    # origin before a bodyless POST can reach a trading control.
    origin = request.headers.get("origin")
    if origin and request.method not in {"GET", "HEAD", "OPTIONS"}:
        # The forwarded scheme counts only from the local proxy (ADR-0023, as uvicorn's
        # --forwarded-allow-ips); anyone else gets the connection's own.
        from app.auth.session import request_scheme
        scheme = request_scheme(request.scope)
        if origin != f"{scheme}://{request.url.netloc}" and origin not in settings.cors_origin_list:
            return JSONResponse({"detail": "Untrusted request origin"}, status_code=403)
    return await call_next(request)


_CAP_PATH = re.compile(rf"/api/strategies/({'|'.join((*CAP_KEYS, QQQ_BOTH))})/cap")


@app.middleware("http")
async def observer_read_only(request: Request, call_next):
    # A backend that lost the single-trader lock serves reads only: every write would
    # land in the database (or settings) the trading backend owns.
    # Login and logout stay open: an observer's status must still be readable (ADR-0023).
    # A live cap may be saved too (ADR-0025): it only acts at the trader's next sizing.
    if (request.method not in {"GET", "HEAD", "OPTIONS"}
            and request.url.path not in ("/api/session/login", "/api/session/logout")
            and not _CAP_PATH.fullmatch(request.url.path)):
        from app.engine import trader_lock
        if trader_lock.is_observer():
            return JSONResponse({"detail": trader_lock.detail()}, status_code=503)
    return await call_next(request)


# The app login (ADR-0023): every route and the WebSocket need a session once a password
# is set, and always in live mode. Order (outermost first): Host guard, CORS, this
# login guard, the observer check, the origin check, the routes.
app.add_middleware(AppLoginMiddleware)

# CORS wraps the login guard, so a 401/403/429 from it still carries the CORS headers
# (the Vite dev UI on :5173 calls the API cross-origin and must read the 401).
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,  # required so the browser sends the session cookie
    allow_methods=["*"],
    allow_headers=["*"],
)

# Added last = runs first: refuse unknown Host names (DNS rebinding) before CORS, the
# origin check or any route. The origin check alone trusts Origin == Host, which a
# rebinding page satisfies under its own name.
app.add_middleware(HostGuardMiddleware)


app.include_router(auth_router)
app.include_router(session_router)
app.include_router(dashboard_router)
app.include_router(journal_router)
app.include_router(logs_router)
app.include_router(strategies_router)
app.include_router(system_router)
app.include_router(ws_router)
app.include_router(iron_fly_router)
app.include_router(qqq_spread_router)
app.include_router(allocation_router)
app.include_router(strategy_caps_router)
app.include_router(chart_router)
app.include_router(research_router)


@app.api_route("/health", methods=["GET", "HEAD"], tags=["system"])
async def health() -> dict:
    """The open liveness probe (no login, ADR-0023): only ``status`` and the booleans
    ``trader`` (false when this backend is an observer or can't send orders) and ``settings_writable``
    (ADR-0008). The mode, the reasons and the rest are on /api/system/status."""
    from app import settings_file
    from app.engine import order_arming
    return {
        "status": "ok",
        "trader": bool(order_arming.health()["trader"]),
        "settings_writable": bool(settings_file.health()["settings_writable"]),
    }


# Serve the built React app same-origin in the packaged desktop build (no-op in dev).
# Registered LAST so its SPA catch-all never shadows ANY API/WS/system route above.
from app.static import mount_frontend  # noqa: E402

mount_frontend(app, settings.frontend_dist)
