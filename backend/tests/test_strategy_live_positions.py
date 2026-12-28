"""Live Strategies page snapshots, using real session stores and stubbed market data."""
import asyncio
from datetime import date, datetime, time, timedelta, timezone
from time import time as unix_time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.services import strategy_positions
from app.services.strategy_summary import ET
from app.strategies.qqq_credit_spread import store as spread_store
from app.strategies.iron_fly import store as fly_store


QQQ = "qqq_credit_spread"
FLY = "xsp_iron_fly"        # the registered fly (the FLY fly was removed, ADR-0013)
URL = "/api/strategies/live-positions"
SESSION_DATE = date(2026, 11, 30)


@pytest.fixture
def client(tmp_path, monkeypatch):
    from app.main import app

    monkeypatch.setattr(strategy_positions, "positions_as_of",
                        lambda: datetime.combine(SESSION_DATE, time(15, 45), ET))
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/positions.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(base.init_db())
    client = TestClient(app)  # No lifespan: engine workers stay stopped.
    try:
        yield client
    finally:
        client.close()
        asyncio.run(engine.dispose())


async def partially_closed_spread(today, opened):
    expiry = today.strftime("%y%m%d")
    short = f"QQQ{expiry}P00640000"
    long = f"QQQ{expiry}P00639000"
    ids = await spread_store.open_leg_trades(QQQ, short, long, 3, 1.30, .90, opened)
    spread = await spread_store.create_session(QQQ, today, status="open", data={
        "trade_ids": ids, "quantity": 4, "open_qty": 2, "filled_credit": .40,
        "entry_order": {"filled": 3},  # one of the requested four never filled
        "signal": {"right": "P", "short_symbol": short, "long_symbol": long,
                   "short_strike": 640, "long_strike": 639},
    })
    spread["realized_pnl"] = await spread_store.close_leg_trades(
        ids, {"sell": 1, "buy": .80}, opened, remaining={"sell": 2, "buy": 2})
    await spread_store.save(spread)
    return spread


async def open_strategies(today):
    opened = datetime.combine(today, time(15), timezone.utc)
    expiry = today.strftime("%y%m%d")
    await partially_closed_spread(today, opened)
    legs = []
    marks = {f".QQQ{expiry}P640": .90, f".QQQ{expiry}P639": .40}
    for role, right, strike, entry, mark in [
        ("short_call", "C", 660, 2.00, 2.80),
        ("short_put", "P", 660, 2.20, 1.80),
        ("long_call", "C", 670, .35, .55),
        ("long_put", "P", 650, .25, .20),
    ]:
        occ = f"XSP{expiry}{right}{strike * 1000:08d}"
        legs.append({"role": role, "action": "SELL" if role.startswith("short") else "BUY",
                     "symbol": f".XSP{expiry}{right}{strike}", "occ": occ,
                     "right": right, "strike": strike, "qty": 2, "entry_price": entry,
                     "status": "open", "exit_qty": 0})
        marks[legs[-1]["symbol"]] = mark
    fly = await fly_store.create_session(FLY, today, status="open", ticker="XSP",
                                         mode="alpaca_paper", contracts=2, expiry=today, legs=legs)
    await fly_store.finalize_entry(fly, FLY, opened)
    # The ledger still has both short calls while the runner works the second stop.
    fly["fills"] = [{"role": leg["role"], "symbol": leg["symbol"], "kind": "entry",
                     "qty": 2, "side": leg["action"], "price": leg["entry_price"],
                     "fee": 2.0, "ts": opened.isoformat()} for leg in legs]
    call = fly["legs"][0]
    call.update(status="stopping", exit_qty=1, exit_price=2.50, order_exit_qty=1)
    fly["fills"].append({"role": call["role"], "symbol": call["symbol"], "kind": "stop",
                         "qty": 1, "price": 2.50, "side": "BUY", "fee": 1.0,
                         "ts": (opened + timedelta(minutes=5)).isoformat()})
    fly["fees"] = 9.0
    await fly_store.save(fly)
    return marks


def test_live_legs_and_pnl_follow_partial_fills_and_new_quotes(client, monkeypatch):
    from app.marketdata import facade

    today = SESSION_DATE
    marks = asyncio.run(open_strategies(today))
    received = {symbol: unix_time() for symbol in marks}

    class Streamer:
        async def quote(self, symbol, timeout):
            return self.cached_quote(symbol)[0]

        def cached_quote(self, symbol):
            mark = marks[symbol]
            return {"bid": mark - .01, "ask": mark + .01}, received[symbol]

    monkeypatch.setattr(facade, "_get_streamer", Streamer)
    response = client.get(URL)
    assert response.status_code == 200
    body = response.json()
    assert body["session_date"] == today.isoformat()
    assert set(body["strategies"]) == {QQQ, FLY, "qqq_range_edge"}
    assert body["strategies"]["qqq_range_edge"]["positions"] == []       # ADR-0032: can't trade yet
    spread, fly = body["strategies"][QQQ], body["strategies"][FLY]
    assert spread["realized_pnl"] == 20
    assert spread["unrealized_pnl"] == -20
    assert {(p["side"], p["quantity"], p["entry_price"], p["mark"], p["unrealized_pnl"])
            for p in spread["positions"]} == {
                ("short", 2, 1.30, .90, 80), ("long", 2, .90, .40, -100)}
    assert fly["realized_pnl"] == -59
    assert fly["unrealized_pnl"] == 30
    by_symbol = {p["symbol"]: p for p in fly["positions"]}
    assert len(by_symbol) == 4
    call = f"XSP{today:%y%m%d}C00660000"
    assert (by_symbol[call]["quantity"], by_symbol[call]["unrealized_pnl"]) == (1, -80)
    assert {(p["side"], p["quantity"], p["entry_price"], p["exit_price"], p["realized_pnl"])
            for p in spread["closed_positions"]} == {
                ("short", 1, 1.30, 1.00, 30), ("long", 1, .90, .80, -10)}
    closed_call, = fly["closed_positions"]
    assert closed_call["symbol"] == call and closed_call["side"] == "short"
    assert (closed_call["quantity"], closed_call["entry_price"],
            closed_call["exit_price"], closed_call["realized_pnl"]) == (1, 2, 2.50, -52)
    assert datetime.fromisoformat(closed_call["exit_time"]) == datetime.combine(
        today, time(15, 5), timezone.utc)

    # A cached quote can still have a bid and ask after the stream has gone stale.
    received[f".XSP{today:%y%m%d}C660"] -= 3600
    updated = client.get(URL).json()["strategies"]
    assert updated[QQQ] == spread
    # The short call's last valid mark this session values it (approximate), so one
    # stale leg doesn't blank the fly's open P&L.
    assert updated[FLY]["unrealized_pnl"] == 30 and updated[FLY]["approximate"] is True
    assert updated[FLY]["realized_pnl"] == -59
    missing = next(p for p in updated[FLY]["positions"] if p["symbol"] == call)
    assert missing["mark"] is None and missing["unrealized_pnl"] == -80
    assert missing["approximate"] and missing["estimated_mark"] == by_symbol[call]["mark"]
    assert len(updated[FLY]["positions"]) == 4

    # All four fly legs remain visible after the final fills, each counted once.
    finished = datetime.combine(today, time(20), timezone.utc)
    async def finish_fly():
        session = await fly_store.get_session(FLY, today)
        for leg in session["legs"]:
            remaining = leg["qty"] - leg["exit_qty"]
            price = marks[leg["symbol"]]
            weighted = (leg.get("exit_price", 0) * leg["exit_qty"] + price * remaining) / leg["qty"]
            side = "BUY" if leg["action"] == "SELL" else "SELL"
            gross = (leg["entry_price"] - weighted) * leg["qty"] * 100 * (1 if side == "BUY" else -1)
            pnl = round(gross - 2 * leg["qty"], 2)  # $1 per contract on each side
            leg.update(status="closed", exit_qty=leg["qty"], exit_time=finished.isoformat(),
                       exit_price=weighted, pnl=pnl)
            session["fills"].append({"role": leg["role"], "symbol": leg["symbol"], "kind": "flatten",
                                     "qty": remaining, "price": price, "side": side, "fee": remaining,
                                     "ts": finished.isoformat()})
            session["fees"] += remaining
            await fly_store.close_leg_trade(leg["trade_id"], weighted, pnl, finished)
        session.update(status="closed", realized_pnl=sum(leg["pnl"] for leg in session["legs"]))
        await fly_store.save(session)

    asyncio.run(finish_fly())
    flat = client.get(URL).json()["strategies"][FLY]
    assert flat["positions"] == [] and flat["unrealized_pnl"] == 0
    assert len(flat["closed_positions"]) == 4
    assert all(p["quantity"] == 2 for p in flat["closed_positions"])
    assert sum(p["realized_pnl"] for p in flat["closed_positions"]) == flat["realized_pnl"] == -36
    last_call = next(p for p in flat["closed_positions"] if p["symbol"] == call)
    assert last_call["exit_price"] == 2.65 and last_call["realized_pnl"] == -134


def test_flat_strategies_show_zero_open_pnl(client):
    response = client.get(URL)
    assert response.status_code == 200
    by_key = response.json()["strategies"]
    assert set(by_key) == {QQQ, FLY, "qqq_range_edge"}
    for snapshot in by_key.values():
        assert snapshot["positions"] == []
        assert snapshot["closed_positions"] == []
        assert snapshot["unrealized_pnl"] == 0
        assert snapshot["realized_pnl"] == 0


def test_working_entry_and_skipped_session(client):
    today = SESSION_DATE
    asyncio.run(spread_store.create_session(QQQ, today, status="entering"))
    asyncio.run(fly_store.create_session(FLY, today, status="skipped"))
    snapshots = client.get(URL).json()["strategies"]
    no_fees = {"unpriced_count": 0, "fees": 0.0, "fees_status": "estimated", "gross_realized": 0.0}
    assert snapshots[QQQ] == {"positions": None, "closed_positions": [],
                              "unrealized_pnl": None, "realized_pnl": 0, "approximate": False,
                              **no_fees, "fees_to_close_est": None}
    assert snapshots[FLY] == {"positions": [], "closed_positions": [],
                              "unrealized_pnl": 0, "realized_pnl": 0, "approximate": False,
                              **no_fees, "fees_to_close_est": 0.0}


def test_position_source_failure_keeps_the_other_strategy_visible(client, monkeypatch):
    read_positions = strategy_positions.live_positions

    async def fail_one_strategy(strat, as_of):
        if strat.key == FLY:
            raise RuntimeError("Fly position store unavailable")
        return await read_positions(strat, as_of)

    monkeypatch.setattr(strategy_positions, "live_positions", fail_one_strategy)
    response = client.get(URL)
    assert response.status_code == 200
    by_key = response.json()["strategies"]
    assert by_key[FLY] is None
    assert by_key[QQQ]["positions"] == [] and by_key[QQQ]["unrealized_pnl"] == 0


@pytest.mark.parametrize("priced", [True, False], ids=["filled", "unpriced"])
def test_completed_spread_after_partial_close(client, priced):
    today = SESSION_DATE
    closed = datetime.combine(today, time(20), timezone.utc)

    async def close_spread():
        spread = await partially_closed_spread(today, closed - timedelta(hours=1))
        ids = spread["data"]["trade_ids"]
        if priced:
            spread["realized_pnl"] += await spread_store.close_leg_trades(
                ids, {"sell": .70, "buy": .60}, closed)
        else:
            await spread_store.close_leg_trades_unpriced(ids, closed)
        spread["data"]["open_qty"] = 0
        spread["status"] = "closed"
        await spread_store.save(spread)

    asyncio.run(close_spread())
    spread = client.get(URL).json()["strategies"][QQQ]
    assert spread["positions"] == [] and spread["unrealized_pnl"] == 0
    closed_legs = {p["side"]: p for p in spread["closed_positions"]}
    assert set(closed_legs) == {"short", "long"}
    for leg in closed_legs.values():
        assert leg["quantity"] == 3
        assert datetime.fromisoformat(leg["exit_time"]) == closed
    if priced:
        short, long = closed_legs["short"], closed_legs["long"]
        assert short["exit_price"] == pytest.approx(.80)
        assert long["exit_price"] == pytest.approx(2 / 3, abs=.0001)
        assert short["realized_pnl"] == 150 and long["realized_pnl"] == -70
        assert spread["realized_pnl"] == short["realized_pnl"] + long["realized_pnl"]
    else:
        # The earlier partial's P&L remains on the records after an unpriced exit.
        assert spread["realized_pnl"] is None
        assert all(p["exit_price"] is None and p["realized_pnl"] is None
                   for p in closed_legs.values())


def test_only_closes_in_new_york_session_are_visible(client):
    from app.db.models import TradeRecord

    today = SESSION_DATE
    midnight = datetime.combine(today, time.min, ET)
    tomorrow = midnight + timedelta(days=1)

    async def add_ledger_exits():
        async with base.session_scope() as session:
            for index, closed in enumerate([midnight - timedelta(seconds=1), midnight,
                                             tomorrow - timedelta(seconds=1), tomorrow]):
                session.add(TradeRecord(
                    strategy_key=FLY, symbol=f"XSP{today:%y%m%d}C0066{index}000",
                    status="closed", side="buy", quantity=1, entry_price=1,
                    exit_price=1.1, pnl=10, exit_time=closed.astimezone(timezone.utc)))

    asyncio.run(add_ledger_exits())
    fly = client.get(URL).json()["strategies"][FLY]
    assert fly["positions"] == []
    assert fly["realized_pnl"] == 20
    assert {p["symbol"] for p in fly["closed_positions"]} == {
        f"XSP{today:%y%m%d}C00661000", f"XSP{today:%y%m%d}C00662000"}


def test_skipped_fly_can_realize_an_unwind_loss(client):
    today = SESSION_DATE
    symbol = f".XSP{today:%y%m%d}C670"
    occ = f"XSP{today:%y%m%d}C00670000"
    bought = datetime.combine(today, time(15), timezone.utc)
    sold = bought + timedelta(seconds=10)
    asyncio.run(fly_store.create_session(
        FLY, today, status="skipped", ticker="XSP", mode="alpaca_paper",
        legs=[{"role": "long_call", "action": "BUY", "symbol": symbol, "occ": occ,
               "qty": 0, "exit_qty": 0, "status": "pending", "entry_price": .50}],
        fills=[{"role": "long_call", "symbol": symbol, "kind": kind, "side": side,
                "price": price, "qty": 1, "fee": 1.0, "ts": when.isoformat()}
               for kind, side, price, when in [
                   ("entry", "BUY", .50, bought), ("unwind", "SELL", .45, sold)]],
        extra_pnl=-5, fees=2, realized_pnl=-7))
    fly = client.get(URL).json()["strategies"][FLY]
    assert fly["positions"] == []
    assert fly["unrealized_pnl"] == 0 and fly["realized_pnl"] == -7
    unwound, = fly["closed_positions"]
    assert (unwound["symbol"], unwound["side"], unwound["quantity"],
            unwound["entry_price"], unwound["exit_price"], unwound["realized_pnl"]) == (
                occ, "long", 1, .50, .45, -7)
    assert datetime.fromisoformat(unwound["exit_time"]) == sold


def test_unverified_interrupted_entry_does_not_publish_zero_pnl(client):
    asyncio.run(fly_store.create_session(FLY, SESSION_DATE, status="expiry_pending",
        reconciliation={"interrupted_entry": True, "expiry": {"status": "ambiguous"}}))
    fly = client.get(URL).json()["strategies"][FLY]
    assert fly["realized_pnl"] is None


@pytest.mark.parametrize("today,close_hour", [(date(2026, 7, 13), 16), (date(2026, 11, 27), 13)],
                         ids=["regular-close", "early-close"])
def test_only_options_past_their_session_close_leave_open_positions(client, monkeypatch, today, close_hour):
    from sqlalchemy import select

    from app.db.models import TradeRecord

    close = datetime.combine(today, time(close_hour), ET)
    as_of = close - timedelta(seconds=1)
    monkeypatch.setattr(strategy_positions, "positions_as_of", lambda: as_of)
    quoted = set()

    async def marks(symbols):
        prices = {symbol: 2.0 for symbol in symbols}
        quoted.update(prices)
        return prices

    monkeypatch.setattr(strategy_positions, "_marks", marks)
    asyncio.run(open_strategies(today))
    previous = today - timedelta(days=7)
    following = today + timedelta(days=7)
    old = f".XSP{previous:%y%m%d}P620"
    future = f"QQQ{following:%y%m%d}P00640000"

    async def add_holdings():
        async with base.session_scope() as db:
            for key, symbol in ((FLY, old), (QQQ, future.replace("QQQ", "QQQ   "))):
                db.add(TradeRecord(strategy_key=key, symbol=symbol, side="buy", quantity=1,
                                   status="open", entry_price=1.0))

    async def ledger():
        async with base.session_scope() as db:
            return (await db.execute(select(
                TradeRecord.id, TradeRecord.status, TradeRecord.quantity, TradeRecord.exit_price,
                TradeRecord.exit_time, TradeRecord.pnl).order_by(TradeRecord.id))).all()

    asyncio.run(add_holdings())
    records = asyncio.run(ledger())
    before = client.get(URL).json()["strategies"]
    expiring_fly = {f"XSP{today:%y%m%d}{suffix}" for suffix in (
        "C00660000", "P00660000", "C00670000", "P00650000")}
    expiring_qqq = {f"QQQ{today:%y%m%d}{suffix}" for suffix in ("P00640000", "P00639000")}
    assert {p["symbol"] for p in before[FLY]["positions"]} == expiring_fly
    assert {p["symbol"] for p in before[QQQ]["positions"]} == expiring_qqq | {future}
    assert quoted == expiring_fly | expiring_qqq | {future}
    assert not before[QQQ].get("expiry_unconfirmed")

    quoted.clear()
    as_of = close
    after = client.get(URL).json()["strategies"]
    assert [p["symbol"] for p in after[FLY]["positions"]] == []
    assert [p["symbol"] for p in after[QQQ]["positions"]] == [future]
    assert quoted == {future}
    assert after[QQQ]["unrealized_pnl"] == 100
    for key in (FLY, QQQ):
        assert after[key]["expiry_unconfirmed"]
        assert after[key]["closed_positions"] == before[key]["closed_positions"]
    assert asyncio.run(ledger()) == records


@pytest.mark.parametrize("survivor", [None, "XSP261201C00742000"])
def test_strategy_detail_skips_expired_options_at_close(client, monkeypatch, survivor):
    from sqlalchemy import select

    from app.db.models import TradeRecord
    from app.engine.manager import engine_manager
    from app.marketdata import facade

    symbol = "XSP261130P00722000"
    close = datetime.combine(SESSION_DATE, time(16), ET)
    path = f"/api/strategies/{FLY}"
    monkeypatch.setattr(engine_manager, "is_running", lambda key: key == FLY)

    async def quote(symbol):
        return {"last": 10}

    async def seed():
        async with base.session_scope() as db:
            for i, instrument in enumerate(filter(None, (survivor, symbol))):
                db.add(TradeRecord(strategy_key=FLY, symbol=instrument, status="open", side="buy",
                                   quantity=1, entry_price=10, entry_time=close - timedelta(hours=2 - i)))

    monkeypatch.setattr(facade, "stock_quote", quote)
    asyncio.run(seed())
    monkeypatch.setattr(strategy_positions, "positions_as_of", lambda: close - timedelta(seconds=1))
    assert client.get(path).json()["position"]["symbol"] == symbol
    monkeypatch.setattr(strategy_positions, "positions_as_of", lambda: close)
    detail = client.get(path).json()
    single = client.get(path + "/position").json()
    multi = client.get(path + "/positions").json()
    if survivor:
        assert detail["phase"] == "in_position"
        assert detail["position"]["symbol"] == single["symbol"] == survivor
        assert multi["count"] == 1 and multi["positions"][0]["symbol"] == survivor
    else:
        assert detail["phase"] == "scanning" and detail["position"] is None
        assert single == {"has_position": False}
        assert multi == {"positions": [], "count": 0}

    async def ledger_status():
        async with base.session_scope() as db:
            return await db.scalar(select(TradeRecord.status).where(TradeRecord.symbol == symbol))

    assert asyncio.run(ledger_status()) == "open"


# --- shares delivered by an expiry --------------------------------------------------------------------
def delivered(side, quantity=100, entry=650.0, key=QQQ):
    """A QQQ day that ended in shares, booked at the strike, as seen the next morning."""
    from app.db.models import TradeRecord

    async def book():
        async with base.session_scope() as db:
            db.add(TradeRecord(strategy_key=key, symbol="QQQ", side=side, quantity=quantity, entry_price=entry,
                               entry_time=datetime(2026, 11, 28, 14, tzinfo=timezone.utc), status="open"))
    asyncio.run(book())


def share_price(monkeypatch, *quotes):
    """The price connection answers with these bid/ask pairs, one per look (None: no quote)."""
    left, asked = list(quotes), []

    async def symbol_nbbo(symbol, *, max_age=None):
        asked.append(symbol)
        return left.pop(0) if len(left) > 1 else left[0]
    monkeypatch.setattr(strategy_positions, "symbol_nbbo", symbol_nbbo)
    monkeypatch.setattr(strategy_positions, "_last_marks", {})
    return asked


@pytest.mark.parametrize("key", [QQQ, "qqq_range_edge"])
@pytest.mark.parametrize("side, want", [("buy", -200.0), ("sell", 200.0)])
def test_delivered_qqq_shares_count_as_shares_at_their_own_price(client, monkeypatch, side, want, key):
    """They were valued at $0 and as 100 contracts: a false loss of $6.5 million."""
    delivered(side, key=key)
    asked = share_price(monkeypatch, (647.99, 648.01))
    spread = client.get(URL).json()["strategies"][key]
    (p,), = [spread["positions"]]
    assert (p["symbol"], p["quantity"], p["mark"], p["unrealized_pnl"]) == ("QQQ", 100, 648.0, want)
    assert spread["unrealized_pnl"] == want and not spread["approximate"] and asked == ["QQQ"]


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_shares_without_a_price_stay_unknown_never_worth_nothing(client, monkeypatch, side):
    from app.services.chart_overlay import pnl_parts
    delivered(side)
    share_price(monkeypatch, None)
    spread = client.get(URL).json()["strategies"][QQQ]
    assert spread["positions"][0]["unrealized_pnl"] is None
    assert spread["unrealized_pnl"] is None and not spread["approximate"]
    assert pnl_parts(spread)["total"] is None                  # what the chart shows and saves


@pytest.mark.parametrize("quote, shares, total", [((647.99, 648.01), -200.0, -220.0), (None, None, None)])
def test_shares_beside_the_new_days_open_spread(client, monkeypatch, quote, shares, total):
    """The spread's own open result is -20; with the shares unknown, the total is unknown too."""
    opened = datetime.combine(SESSION_DATE, time(15), timezone.utc)
    asyncio.run(partially_closed_spread(SESSION_DATE, opened))
    delivered("buy")
    share_price(monkeypatch, quote)

    async def option_nbbo(root, expiry, strike, right, *, max_age=None):
        mark = {640: .90, 639: .40}[int(strike)]
        return mark - .01, mark + .01
    monkeypatch.setattr(strategy_positions, "option_nbbo", option_nbbo)
    spread = client.get(URL).json()["strategies"][QQQ]
    legs = {p["symbol"]: p["unrealized_pnl"] for p in spread["positions"]}
    assert len(legs) == 3 and legs["QQQ"] == shares and sorted(v for k, v in legs.items() if k != "QQQ") == [-100, 80]
    assert spread["unrealized_pnl"] == total


def test_shares_keep_their_last_price_of_the_day_when_a_quote_is_missing(client, monkeypatch):
    delivered("buy")
    share_price(monkeypatch, (651.99, 652.01), None)
    assert client.get(URL).json()["strategies"][QQQ]["unrealized_pnl"] == 200
    spread = client.get(URL).json()["strategies"][QQQ]
    assert spread["unrealized_pnl"] == 200 and spread["approximate"]
    assert "QQQ at its last mark 652.00" in spread["approximate_reason"]


@pytest.mark.parametrize("symbol, shares", [
    ("SPY", True), ("QQQ", True), ("QQQ261130P00640000", False), ("QQQ   261130P00640000", False),
    (".XSP261130P660", False), (".XSP", False), ("", False)])
def test_only_a_plain_ticker_is_a_share(symbol, shares):
    assert strategy_positions.is_share(symbol) == shares
