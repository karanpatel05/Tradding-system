"""Suite-wide fixtures."""
import pytest

from app.services import market


def pytest_configure(config):
    config.addinivalue_line("markers", "expects_blocked_network: this test makes the network "
                                       "guard refuse a connection on purpose")


@pytest.fixture(autouse=True)
def _never_write_real_env(monkeypatch, tmp_path):
    """The settings file (app.settings_file.env_path) is a temp file in every test,
    never backend/.env; and no test is the live service unless it opts in."""
    monkeypatch.setenv("APP_ENV_FILE", str(tmp_path / "settings.env"))
    monkeypatch.delenv("TS_LIVE_SERVICE", raising=False)


@pytest.fixture(autouse=True)
def _no_network_attempts(request):
    """A test that tried to use the network fails, even if the code under test
    swallowed the error (tests/_net_guard.py blocks the attempt itself)."""
    from tests import _net_guard
    _net_guard.attempts.clear()
    yield
    if _net_guard.attempts and not request.node.get_closest_marker("expects_blocked_network"):
        pytest.fail(f"{request.node.nodeid} tried to use the network: "
                    f"{sorted(set(_net_guard.attempts))}", pytrace=False)


@pytest.fixture(autouse=True)
def _never_armed(monkeypatch, request):
    """Every test starts and ends in a process that can't write to Alpaca (ADR-0029)."""
    from app.engine import order_arming
    monkeypatch.setattr(order_arming, "_armed", False)
    monkeypatch.setattr(order_arming, "_why", order_arming.NOT_LIVE)
    yield
    left = order_arming.is_armed()           # before monkeypatch puts the old value back
    if left and "armed" not in request.fixturenames:
        pytest.fail(f"{request.node.nodeid} left the process able to send orders", pytrace=False)


@pytest.fixture(autouse=True)
def _the_runners_test_key(monkeypatch):
    """The QQQ runner's own tests trade as "qqq_test", which its line of strategies doesn't name.
    Only where the runner is loaded already."""
    import sys
    if (runner := sys.modules.get("app.strategies.qqq_credit_spread.runner")) is not None:
        monkeypatch.setattr(runner, "LOST_ORDERS_FOR", (*runner.LOST_ORDERS_FOR, "qqq_test"))


@pytest.fixture(autouse=True)
def _hand_closes_forget():
    """What one test noticed as closed at Alpaca isn't known in the next."""
    yield
    import sys
    if (mod := sys.modules.get("app.strategies.qqq_credit_spread.hand_closes")) is not None:
        mod._seen.clear()
        mod._alerted.clear()
    if (mod := sys.modules.get("app.strategies.qqq_credit_spread.expiry")) is not None:
        mod._account_seen = None               # the account's shares, as last read for the banner


@pytest.fixture(autouse=True)
def _no_live_key_file(monkeypatch, tmp_path):
    """No test reads the user's live keys, whatever the account mode (ADR-0029)."""
    from app.broker import account_mode
    monkeypatch.setattr(account_mode, "live_file_path", lambda: tmp_path / "absent" / ".env.live")
    monkeypatch.setattr(account_mode, "_startup_passed", False)
    account_mode.reset()
    yield
    account_mode.reset()


@pytest.fixture(autouse=True)
def _offline_alpaca(monkeypatch):
    """The Alpaca client's real transport is replaced in every test: a request that wasn't
    scripted fails as it would with no connection, and never leaves this process."""
    import httpx

    class NoTransport(httpx.AsyncBaseTransport):
        def __init__(self, *args, **kwargs):
            pass

        async def handle_async_request(self, req):
            raise httpx.ConnectError(f"unscripted request in a test: {req.method} {req.url}")
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", NoTransport)


@pytest.fixture
def armed(_never_armed, _offline_alpaca, monkeypatch):
    """The one way a test gets a process that may write to (a fake) Alpaca. Always
    cleared; any other test that ends armed fails (``_never_armed``)."""
    from app.engine import order_arming
    monkeypatch.setattr(order_arming, "_armed", True)


@pytest.fixture
def settings_writer(monkeypatch, tmp_path):
    """This test process may save settings (as the live service): returns the temp
    settings file the writer targets."""
    path = tmp_path / "settings.env"
    monkeypatch.setenv("APP_ENV_FILE", str(path))
    monkeypatch.setenv("TS_LIVE_SERVICE", "1")
    return path


@pytest.fixture(autouse=True)
def _isolate_qqq_share_evidence(monkeypatch, tmp_path):
    """QQQ's forced-liquidation evidence (backend/data_cache/qqq-forced-share-liquidation
    .jsonl) is the only record that confirms Alpaca's broker marker: no test ever writes
    its made-up orders there, and the seen-order set starts empty in every test."""
    from app.strategies.qqq_credit_spread import expiry
    monkeypatch.setattr(expiry, "_evidence_path", lambda: tmp_path / "qqq-share-evidence.jsonl")
    monkeypatch.setattr(expiry, "_seen_share_orders", set())


@pytest.fixture(autouse=True)
def _no_pause_left():
    """Pause's block in memory (engine.entry_block) never carries over to the next test."""
    from app.engine import entry_block
    entry_block._blocked.clear()
    entry_block._numbers.clear()
    yield
    entry_block._blocked.clear()
    entry_block._numbers.clear()


@pytest.fixture(autouse=True)
def _reset_equity_preview_cache():
    """The sizing preview caches Alpaca equity for 30 s; never carry it between tests."""
    from app.services import fund_allocation
    fund_allocation.reset_equity_cache()
    yield
    fund_allocation.reset_equity_cache()


class _EmptyHistory:
    async def get_bars(self, *args, **kwargs):
        return []


@pytest.fixture(autouse=True)
def _isolate_weekly_refresh(monkeypatch):
    """Reading the overview's weekly % schedules a background candle refresh. Keep
    it off the real feed and stop it leaking a pending task into the next test.
    Tests that need a specific provider monkeypatch over this one."""
    market._weekly_cache.clear()
    market._weekly_task = None
    monkeypatch.setattr(market, "_history_provider", lambda: _EmptyHistory())
    yield
    task = market._weekly_task
    if task is not None and not task.done():
        task.cancel()
    market._weekly_cache.clear()
    market._weekly_task = None


@pytest.fixture(autouse=True)
def _isolate_broker_probe():
    """pytest-asyncio gives each test its own loop: never let one test's in-flight
    Tastytrade probe (possibly a deliberately hung one) leak into the next."""
    from app.broker import status as st

    def _reset():
        for task in [st._inflight, *st._tasks]:
            if task is not None and not task.done():
                task.cancel()
        st._tasks.clear()
        st._inflight = None
        st._inflight_forced = False
        for task in list(st._alert_tasks):
            if not task.done():
                task.cancel()
        st._alert_tasks.clear()
        st._alert.update(streak=0, alerted=None, started=False)   # state-change alerts

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _reset_last_marks():
    """Live positions remember each leg's last mark per session; never carry one
    between tests."""
    from app.services import strategy_positions
    strategy_positions._last_marks.clear()
    yield
    strategy_positions._last_marks.clear()


@pytest.fixture(autouse=True)
def _reset_qqq_ps_cache():
    """The QQQ daemon command-line cache (30 s per pid) never carries between tests."""
    from app.strategies.qqq_credit_spread import strategy as qqq_strategy
    qqq_strategy._PS_CACHE.clear()
    yield
    qqq_strategy._PS_CACHE.clear()


@pytest.fixture(autouse=True)
def _reset_order_history_cache():
    """The ledger caches the app's order history per process; never across tests."""
    from app.broker import ledger
    ledger.reset_history_cache()
    yield
    ledger.reset_history_cache()


@pytest.fixture(autouse=True)
def _no_trade_stream(monkeypatch):
    """No test opens Alpaca's trade stream from the app lifespan; the listener's own
    tests (test_trade_stream.py) turn it back on with a fake websocket."""
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "trade_stream_shadow", False)


@pytest.fixture(autouse=True)
def _no_startup_fee_reads(request, monkeypatch):
    """Starting the app in a test never reads Alpaca's fee activities. The reconciler's
    own tests keep the real loop (they script what it reads)."""
    if request.module.__name__.endswith("test_fee_reconciler"):
        return
    import asyncio

    from app.services import fee_reconciler

    async def idle(*args, **kwargs):
        await asyncio.Event().wait()
    monkeypatch.setattr(fee_reconciler, "monitor_fees", idle)


@pytest.fixture(autouse=True)
def _no_live_spot(monkeypatch):
    """The open-P&L far-OTM check never reads a real feed in tests (spot unknown, so an
    unquoted short stays unknown); tests that need a spot set it themselves."""
    from app.services import strategy_positions

    async def unknown(root):
        return None
    monkeypatch.setattr(strategy_positions, "_spot", unknown)


@pytest.fixture(autouse=True)
def _no_unscripted_account_activities(request, monkeypatch):
    """XSP / iron fly tests never read the real Alpaca account activities (the shared
    paper account): the settlement true-up's read is replaced by a recorder, and a test
    that reaches it without scripting it (monkeypatching account_activities itself, or
    using the ``scripted_no_activities`` fixture) FAILS at teardown."""
    name = request.module.__name__
    if "fly" not in name and "xsp" not in name:
        yield
        return
    from app.broker import activities
    calls = []

    async def unscripted(*args, **kwargs):
        calls.append((args, kwargs))
        return []
    monkeypatch.setattr(activities, "account_activities", unscripted)
    yield
    if calls:
        pytest.fail(f"{request.node.nodeid}: read Alpaca account activities without "
                    f"scripting them ({len(calls)} call(s))", pytrace=False)


@pytest.fixture
def scripted_no_activities(monkeypatch):
    """Script Alpaca's account activities as empty (nothing posted): the settlement
    true-up stays provisional."""
    from app.broker import activities
    calls = []

    async def none(*args, **kwargs):
        calls.append((args, kwargs))
        return []
    monkeypatch.setattr(activities, "account_activities", none)
    return calls


@pytest.fixture(autouse=True)
def _isolate_app_login(monkeypatch, tmp_path):
    """The app password, its sessions' in-memory state and the script tokens live in a
    temp secrets folder in every test, never ~/Library/Application Support/TradingSystem
    (ADR-0023): no test sees the user's real password or tokens."""
    from app.auth import session as app_login
    monkeypatch.setenv("TS_SECRETS_DIR", str(tmp_path / "secrets"))
    app_login.reset_state()
    yield
    app_login.reset_state()


@pytest.fixture(autouse=True)
def _isolate_live_caps():
    """No saved live caps (ADR-0025) carry between tests: an empty, loaded mirror (so the
    environment value or 1 applies) and no entry marked as sized."""
    from app.broker import account_mode
    from app.services import strategy_caps
    account_mode.set_db_caps({})
    account_mode._sized.clear()
    strategy_caps.reset_state()
    yield
    account_mode.set_db_caps({})
    account_mode._sized.clear()


@pytest.fixture(autouse=True)
def _quiet_kill_followup(monkeypatch):
    """K1's post-kill reconcile calls each strategy's real hook and schedules a second
    pass a minute later: off by default (no hooks, no pending task), on in
    tests/test_kill_followup.py."""
    from app.engine import kill_followup
    monkeypatch.setattr(kill_followup, "_hooks", lambda: [])
    monkeypatch.setattr(kill_followup, "schedule_second_pass", lambda: None)
    yield
    kill_followup.reset_state()


@pytest.fixture(autouse=True)
def _clear_calendar_overrides():
    """No test leaves an Alpaca calendar override (a day "closed") for the next."""
    from app.services import trading_calendar
    trading_calendar._alpaca.clear()
    yield
    trading_calendar._alpaca.clear()
