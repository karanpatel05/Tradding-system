"""ADR-0010 step 4b: submit_combo_order(position_intent="open") skips the app-ledger
scan (a full /v2/orders?status=all history read per try) for callers that always open;
everything else about the order is unchanged, and closing paths never pass it."""
import ast
import json
from pathlib import Path

import httpx
import pytest

from app.broker import orders as ord_mod
from app.config import get_settings
from app.db.base import init_db
from tests.test_orders_alpaca import LEG_A, LEG_B, OCC_A, OCC_B, Broker, _mock

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")

APP = Path(__file__).resolve().parents[1] / "app"


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PK")
    monkeypatch.setattr(s, "apca_api_secret_key", "sk")
    monkeypatch.setattr(s, "apca_api_base_url", "https://paper-api.alpaca.markets")
    monkeypatch.setattr(s, "enable_live_orders", True)


def _legs():
    return [{**LEG_A, "action": "SELL"}, {**LEG_B, "action": "BUY"}]


def _history_reads(broker):
    return [r for r in broker.requests if r.method == "GET" and r.url.path == "/v2/orders"]


@pytest.mark.asyncio
async def test_explicit_open_skips_the_ledger_scan(monkeypatch):
    await init_db()
    broker = PosBroker()                                          # account flat in every leg
    _mock(monkeypatch, broker)
    out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0, action="SELL",
                                           strategy_key="xsp_iron_fly", position_intent="open")
    assert out["transmitted"] is True
    assert _history_reads(broker) == []                       # no history paging
    assert [r.url.path for r in broker.requests if r.method == "GET"] == ["/v2/positions"]
    legs = {l["symbol"]: l["position_intent"] for l in broker.posts[-1]["legs"]}
    assert legs == {OCC_A: "sell_to_open", OCC_B: "buy_to_open"}
    assert broker.posts[-1]["client_order_id"].startswith("tsys-xsp_iron_fly-")   # intent row


class PosBroker(Broker):
    """Broker plus GET /v2/positions."""

    def __init__(self, positions=None, positions_status=200, **kw):
        super().__init__(**kw)
        self.positions = [] if positions is None else positions
        self.positions_status = positions_status

    def __call__(self, req):
        if req.method == "GET" and req.url.path == "/v2/positions":
            self.requests.append(req)
            if self.positions_status != 200:
                return httpx.Response(self.positions_status, json={"message": "down"})
            if self.positions is None:
                return httpx.Response(200, content=b"")           # empty 200
            return httpx.Response(200, json=self.positions)
        return super().__call__(req)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["held_opposite", "held_same_side", "unreadable",
                                 "empty_body", "not_a_list"])
async def test_explicit_open_falls_back_to_the_ledger_when_a_leg_is_not_flat(monkeypatch, how):
    """A wrong "open" claim can never add to an existing position: if the account holds
    a leg (or positions can't be read), the full ledger check decides, as before."""
    await init_db()
    held = {"id": "e1", "client_order_id": "tsys-xsp_iron_fly-QQQ-aaaa", "order_class": "mleg",
            "status": "filled", "filled_qty": "1", "symbol": "",
            "legs": [{"symbol": OCC_A, "side": "buy", "filled_qty": "1"}]}
    if how == "unreadable":
        broker = PosBroker(positions_status=500, orders=[held])
    elif how in ("empty_body", "not_a_list"):
        broker = PosBroker(orders=[held])
        broker.positions = None if how == "empty_body" else {"positions": []}
    else:
        qty, side = ("1", "long") if how == "held_opposite" else ("-1", "short")
        broker = PosBroker(positions=[{"symbol": OCC_A, "qty": qty, "side": side,
                                        "asset_class": "us_option"}], orders=[held])
    _mock(monkeypatch, broker)
    out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0, action="SELL",
                                           position_intent="open")
    assert out["transmitted"] is True
    assert len(_history_reads(broker)) >= 1                       # ledger consulted
    legs = {l["symbol"]: l["position_intent"] for l in broker.posts[-1]["legs"]}
    assert legs[OCC_A] == "sell_to_close"                         # app holds A long: a close


@pytest.mark.asyncio
async def test_without_it_the_ledger_still_decides_open_or_close(monkeypatch):
    await init_db()
    # The app is short 1 of leg A (its own filled mleg): buying A back is a close.
    held = {"id": "e1", "client_order_id": "tsys-xsp_iron_fly-QQQ-aaaa", "order_class": "mleg",
            "status": "filled", "filled_qty": "1", "symbol": "",
            "legs": [{"symbol": OCC_A, "side": "sell", "filled_qty": "1"}]}
    broker = Broker(orders=[held])
    _mock(monkeypatch, broker)
    out = await ord_mod.submit_combo_order("QQQ", [{**LEG_A, "action": "BUY"}], net_price=1.0)
    assert out["transmitted"] is True
    assert len(_history_reads(broker)) >= 1
    assert broker.posts[-1]["legs"][0]["position_intent"] == "buy_to_close"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["close", "OPEN", "buy_to_open", ""])
async def test_any_other_value_is_refused_before_anything(monkeypatch, value):
    broker = Broker()
    _mock(monkeypatch, broker)
    out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0, position_intent=value)
    assert out["transmitted"] is False and "position_intent" in out["detail"]
    assert broker.requests == []


@pytest.mark.asyncio
async def test_the_gates_still_apply_with_explicit_open(monkeypatch):
    broker = Broker()
    _mock(monkeypatch, broker)
    monkeypatch.setattr(get_settings(), "enable_live_orders", False)      # routing off
    out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0, position_intent="open")
    assert out["transmitted"] is False and out.get("paper") is True
    monkeypatch.setattr(get_settings(), "enable_live_orders", True)
    monkeypatch.setattr(get_settings(), "apca_api_base_url", "https://api.alpaca.markets")
    out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0, position_intent="open")
    assert out["transmitted"] is False                                     # paper lock
    monkeypatch.setattr(get_settings(), "apca_api_base_url", "https://paper-api.alpaca.markets")
    monkeypatch.setattr(ord_mod, "_observer_blocked", lambda: {"transmitted": False, "detail": "observer"})
    out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0, position_intent="open")
    assert out == {"transmitted": False, "detail": "observer"}
    assert broker.posts == []


_CLOSING = ("unwind", "close", "flatten", "stop", "exit", "kill", "backstop", "settle", "cancel")


def test_closing_paths_never_pass_position_intent():
    """The kill switch's flatten, the iron-fly unwind/stop/backstop paths and every other
    close keep the ledger check: no function whose name says it closes calls
    submit_combo_order with position_intent."""
    offenders = []
    for path in APP.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not any(word in fn.name.lower() for word in _CLOSING):
                continue
            for node in ast.walk(fn):
                if _combo_with_intent(node):
                    offenders.append(f"{path.relative_to(APP.parent)}:{node.lineno} in {fn.name}")
    assert offenders == []


def _combo_with_intent(node) -> bool:
    """A submit_combo_order(...) call passing position_intent (submit_option_order's
    own position_intent, e.g. "buy_to_close", is a different parameter)."""
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
    return name == "submit_combo_order" and any(k.arg == "position_intent" for k in node.keywords)


def test_the_kill_switch_never_calls_the_combo_with_position_intent():
    src = (APP / "broker" / "orders.py").read_text()
    tree = ast.parse(src)
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and "flatten" in fn.name:
            for node in ast.walk(fn):
                assert not _combo_with_intent(node), fn.name


def test_the_pin_would_catch_a_closing_caller():
    src = ("async def unwind_fly():\n"
           "    await orders.submit_combo_order('XSP', legs, position_intent='open')\n")
    calls = [n for n in ast.walk(ast.parse(src)) if _combo_with_intent(n)]
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_the_explicit_open_entry_is_timed_including_its_positions_read(monkeypatch):
    """#81's instrumentation covers this path: the record starts at order-layer entry
    (so the /v2/positions read counts in request_to_submit_ms) and the read is timed."""
    from app.broker import latency
    latency.reset()
    await init_db()
    _mock(monkeypatch, PosBroker())
    out = await ord_mod.submit_combo_order("QQQ", _legs(), net_price=1.0, action="SELL",
                                           position_intent="open")
    assert out["transmitted"] is True
    snap = latency.snapshot()
    rec = snap["orders"][0]
    assert rec["request_to_submit_ms"] is not None and rec["post_ms"] is not None
    assert snap["http"]["GET /v2/positions"]["n"] == 1
    assert "GET /v2/orders" not in snap["http"]                 # no history paging
    latency.reset()
