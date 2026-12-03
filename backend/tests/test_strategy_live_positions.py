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
SPY = "spy_iron_fly"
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
        occ = f"SPY{expiry}{right}{strike * 1000:08d}"
        legs.append({"role": role, "action": "SELL" if role.startswith("short") else "BUY",
                     "symbol": f".SPY{expiry}{right}{strike}", "occ": occ,
                     "right": right, "strike": strike, "qty": 2, "entry_price": entry,
                     "status": "open", "exit_qty": 0})
        marks[legs[-1]["symbol"]] = mark
    fly = await fly_store.create_session(SPY, today, status="open", ticker="SPY",
                                         mode="alpaca_paper", contracts=2, expiry=today, legs=legs)
    await fly_store.finalize_entry(fly, SPY, opened)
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
    assert set(body["strategies"]) == {QQQ, SPY, "xsp_iron_fly"}
    assert body["strategies"]["xsp_iron_fly"]["positions"] == []
    spread, fly = body["strategies"][QQQ], body["strategies"][SPY]
    assert spread["realized_pnl"] == 20
    assert spread["unrealized_pnl"] == -20
    assert {(p["side"], p["quantity"], p["entry_price"], p["mark"], p["unrealized_pnl"])
            for p in spread["positions"]} == {
                ("short", 2, 1.30, .90, 80), ("long", 2, .90, .40, -100)}
    assert fly["realized_pnl"] == -59
    assert fly["unrealized_pnl"] == 30
    by_symbol = {p["symbol"]: p for p in fly["positions"]}
    assert len(by_symbol) == 4
    call = f"SPY{today:%y%m%d}C00660000"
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
    received[f".SPY{today:%y%m%d}C660"] -= 3600
    updated = client.get(URL).json()["strategies"]
    assert updated[QQQ] == spread
    assert updated[SPY]["unrealized_pnl"] is None
    assert updated[SPY]["realized_pnl"] == -59
    missing = next(p for p in updated[SPY]["positions"] if p["symbol"] == call)
    assert missing["mark"] is None and missing["unrealized_pnl"] is None
    assert len(updated[SPY]["positions"]) == 4

    # All four fly legs remain visible after the final fills, each counted once.
    finished = datetime.combine(today, time(20), timezone.utc)
    async def finish_fly():
        session = await fly_store.get_session(SPY, today)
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
    flat = client.get(URL).json()["strategies"][SPY]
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
    assert set(by_key) == {QQQ, SPY, "xsp_iron_fly"}
    for snapshot in by_key.values():
        assert snapshot["positions"] == []
        assert snapshot["closed_positions"] == []
        assert snapshot["unrealized_pnl"] == 0
        assert snapshot["realized_pnl"] == 0


def test_working_entry_and_skipped_session(client):
    today = SESSION_DATE
    asyncio.run(spread_store.create_session(QQQ, today, status="entering"))
    asyncio.run(fly_store.create_session(SPY, today, status="skipped"))
    snapshots = client.get(URL).json()["strategies"]
    assert snapshots[QQQ] == {"positions": None, "closed_positions": [],
                              "unrealized_pnl": None, "realized_pnl": 0, "approximate": False}
    assert snapshots[SPY] == {"positions": [], "closed_positions": [],
                              "unrealized_pnl": 0, "realized_pnl": 0, "approximate": False}


def test_position_source_failure_keeps_the_other_strategy_visible(client, monkeypatch):
    read_positions = strategy_positions.live_positions

    async def fail_one_strategy(strat, as_of):
        if strat.key == SPY:
            raise RuntimeError("Fly position store unavailable")
        return await read_positions(strat, as_of)

    monkeypatch.setattr(strategy_positions, "live_positions", fail_one_strategy)
    response = client.get(URL)
    assert response.status_code == 200
    by_key = response.json()["strategies"]
    assert by_key[SPY] is None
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
                    strategy_key=SPY, symbol=f"SPY{today:%y%m%d}C0066{index}000",
                    status="closed", side="buy", quantity=1, entry_price=1,
                    exit_price=1.1, pnl=10, exit_time=closed.astimezone(timezone.utc)))

    asyncio.run(add_ledger_exits())
    fly = client.get(URL).json()["strategies"][SPY]
    assert fly["positions"] == []
    assert fly["realized_pnl"] == 20
    assert {p["symbol"] for p in fly["closed_positions"]} == {
        f"SPY{today:%y%m%d}C00661000", f"SPY{today:%y%m%d}C00662000"}


def test_skipped_fly_can_realize_an_unwind_loss(client):
    today = SESSION_DATE
    symbol = f".SPY{today:%y%m%d}C670"
    occ = f"SPY{today:%y%m%d}C00670000"
    bought = datetime.combine(today, time(15), timezone.utc)
    sold = bought + timedelta(seconds=10)
    asyncio.run(fly_store.create_session(
        SPY, today, status="skipped", ticker="SPY", mode="alpaca_paper",
        legs=[{"role": "long_call", "action": "BUY", "symbol": symbol, "occ": occ,
               "qty": 0, "exit_qty": 0, "status": "pending", "entry_price": .50}],
        fills=[{"role": "long_call", "symbol": symbol, "kind": kind, "side": side,
                "price": price, "qty": 1, "fee": 1.0, "ts": when.isoformat()}
               for kind, side, price, when in [
                   ("entry", "BUY", .50, bought), ("unwind", "SELL", .45, sold)]],
        extra_pnl=-5, fees=2, realized_pnl=-7))
    fly = client.get(URL).json()["strategies"][SPY]
    assert fly["positions"] == []
    assert fly["unrealized_pnl"] == 0 and fly["realized_pnl"] == -7
    unwound, = fly["closed_positions"]
    assert (unwound["symbol"], unwound["side"], unwound["quantity"],
            unwound["entry_price"], unwound["exit_price"], unwound["realized_pnl"]) == (
                occ, "long", 1, .50, .45, -7)
    assert datetime.fromisoformat(unwound["exit_time"]) == sold


@pytest.mark.parametrize("assigned,exercised", [(0, 0), (1, 1), (1, 0)])
def test_expiry_outcomes_and_delivered_stock_on_home(client, monkeypatch, assigned, exercised):
    from app.marketdata import facade
    from app.strategies.iron_fly import expiry_evidence, spy_settlement

    today = SESSION_DATE
    marks = asyncio.run(open_strategies(today))
    marks["SPY"] = 662.00
    monkeypatch.setattr(strategy_positions, "positions_as_of",
                        lambda: datetime.combine(today, time(18), ET))

    class Streamer:
        async def quote(self, symbol, timeout):
            return self.cached_quote(symbol)[0]

        def cached_quote(self, symbol):
            mark = marks[symbol]
            return {"bid": mark - .01, "ask": mark + .01}, unix_time()

    monkeypatch.setattr(facade, "_get_streamer", Streamer)

    async def evidence(session):
        outcomes = {}
        for leg in session["legs"]:
            role = leg["role"]
            qty = leg["qty"] - leg["exit_qty"]
            delivery = (assigned if role == "short_call" else
                        exercised if role == "long_call" else 0)
            shares = delivery * (-100 if role == "short_call" else 100)
            cash = -leg["strike"] * shares
            events = []
            if delivery:
                events.append({"id": "delivery-" + role, "quantity": delivery,
                               "type": "OPASN" if role == "short_call" else "OPEXC",
                               "shares": shares, "cash": cash})
            if qty > delivery:
                events.append({"id": "expiry-" + role, "type": "OPEXP", "quantity": qty - delivery})
            outcomes[role] = {"events": events, "quantity": qty, "shares": shares, "cash": cash}
        return {"status": "confirmed", "issues": [], "legs": outcomes,
                "shares": sum(v["shares"] for v in outcomes.values()),
                "cash": sum(v["cash"] for v in outcomes.values())}

    async def book_expiry():
        fly = await fly_store.get_session(SPY, today)
        fly["close_time"] = datetime.combine(today, time(16), ET)
        return await spy_settlement.reconcile_session_expiry(fly)

    monkeypatch.setattr(expiry_evidence, "reconcile_spy_expiry", evidence)
    session = asyncio.run(book_expiry())
    fly = client.get(URL).json()["strategies"][SPY]
    closes = fly["closed_positions"]
    assert sum(row["quantity"] for row in closes) == 8
    stop, = [row for row in closes if "outcome" not in row]
    assert (stop["quantity"], stop["exit_price"], stop["realized_pnl"]) == (1, 2.50, -52)
    deliveries = [row for row in closes if row.get("outcome") in ("Assigned", "Exercised")]
    assert len(deliveries) == assigned + exercised
    assert all(row["exit_price"] is None and row["realized_pnl"] is None for row in deliveries)
    assert all(row["exit_price"] == 0 and row["realized_pnl"] is not None
               for row in closes if row.get("outcome") == "Expired")
    if assigned == exercised:
        assert fly["positions"] == [] and fly["unrealized_pnl"] == 0 and "expiry" not in fly
        # Entry premium $720, stop buyback $250, fees $9. Opposing deliveries cost $1,000.
        assert fly["realized_pnl"] == session["realized_pnl"] == 461 - 1000 * assigned
    else:
        assert fly["expiry"]["status"] == "shares_open" and fly["expiry"]["shares"] == -100
        assert fly["realized_pnl"] == 461
        stock, = fly["positions"]
        assert (stock["symbol"], stock["side"], stock["quantity"], stock["entry_price"],
                stock["mark"], stock["unrealized_pnl"]) == ("SPY", "short", 100, 660, 662, -200)
        assert fly["unrealized_pnl"] == -200


@pytest.mark.parametrize("proof_status", ["pending", "ambiguous"])
def test_expiration_waiting_for_broker_proof_on_home(client, monkeypatch, proof_status):
    from app.services import strategy_summary

    async def no_quotes(symbols):
        assert list(symbols) == []
        return {}
    monkeypatch.setattr(strategy_positions, "_marks", no_quotes)
    today = SESSION_DATE
    asyncio.run(open_strategies(today))

    async def pending():
        fly = await fly_store.get_session(SPY, today)
        fly.update(status="expiry_pending", reconciliation={"expiry": {"status": proof_status}})
        await fly_store.save(fly)

    asyncio.run(pending())
    before = asyncio.run(fly_store.get_session(SPY, today))
    monkeypatch.setattr(strategy_positions, "positions_as_of",
                        lambda: datetime.combine(today, time(18), ET))
    monkeypatch.setattr(strategy_summary, "today_et", lambda: today)
    fly = client.get(URL).json()["strategies"][SPY]
    assert fly["positions"] == []
    assert fly["expiry"] == {"status": "expiry_pending", "date": str(today), "shares": None,
                             "review_required": proof_status == "ambiguous"}
    # The one bought-back short lost $50 gross. All nine dollars of fees are booked.
    assert fly["expiry_unconfirmed"] and fly["realized_pnl"] == -59 and fly["unrealized_pnl"] == 0
    assert [row["realized_pnl"] for row in fly["closed_positions"]] == [-52]
    listing = client.get("/api/strategies").json()["strategies"]
    summary = next(s for s in listing if s["key"] == SPY)
    assert summary["session_pnl"] == summary["month_pnl"] == summary["year_pnl"] == -59
    assert asyncio.run(fly_store.get_session(SPY, today)) == before


def test_unverified_interrupted_entry_does_not_publish_zero_pnl(client):
    asyncio.run(fly_store.create_session(SPY, SESSION_DATE, status="expiry_pending",
        reconciliation={"interrupted_entry": True, "expiry": {"status": "ambiguous"}}))
    fly = client.get(URL).json()["strategies"][SPY]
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
    old = f".SPY{previous:%y%m%d}P620"
    future = f"QQQ{following:%y%m%d}P00640000"

    async def add_holdings():
        async with base.session_scope() as db:
            for key, symbol in ((SPY, old), (SPY, "SPY"), (QQQ, future.replace("QQQ", "QQQ   "))):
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
    expiring_spy = {f"SPY{today:%y%m%d}{suffix}" for suffix in (
        "C00660000", "P00660000", "C00670000", "P00650000")}
    expiring_qqq = {f"QQQ{today:%y%m%d}{suffix}" for suffix in ("P00640000", "P00639000")}
    assert {p["symbol"] for p in before[SPY]["positions"]} == expiring_spy | {"SPY"}
    assert {p["symbol"] for p in before[QQQ]["positions"]} == expiring_qqq | {future}
    assert quoted == expiring_spy | expiring_qqq | {"SPY", future}
    assert not before[QQQ].get("expiry_unconfirmed")

    quoted.clear()
    as_of = close
    after = client.get(URL).json()["strategies"]
    assert [p["symbol"] for p in after[SPY]["positions"]] == ["SPY"]
    assert [p["symbol"] for p in after[QQQ]["positions"]] == [future]
    assert quoted == {"SPY", future}
    assert after[SPY]["unrealized_pnl"] == 1
    assert after[QQQ]["unrealized_pnl"] == 100
    for key in (SPY, QQQ):
        assert after[key]["expiry_unconfirmed"]
        assert after[key]["closed_positions"] == before[key]["closed_positions"]
    assert asyncio.run(ledger()) == records


@pytest.mark.parametrize("done_today", [False, True], ids=["partial", "complete"])
def test_today_shows_only_todays_disposition_of_delivered_shares(client, monkeypatch, done_today):
    from app.db.models import TradeRecord

    today = SESSION_DATE
    yesterday = today - timedelta(days=1)
    started = datetime.combine(yesterday, time(16), ET)
    exit_at = datetime.combine(today, time(11), ET)
    fills = [{"order_id": "exit1", "quantity": 10, "price": 651, "time": started.isoformat()},
             {"order_id": "exit2", "quantity": 90 if done_today else 30, "price": 652,
              "time": exit_at.isoformat()}]
    closed_qty = sum(f["quantity"] for f in fills)
    pnl = 10 + 2 * fills[1]["quantity"]

    async def record_delivery():
        async with base.session_scope() as db:
            stock = TradeRecord(strategy_key=SPY, symbol="SPY", status="closed" if done_today else "open",
                                side="buy", quantity=100 if done_today else 100 - closed_qty,
                                entry_price=650, transmitted=True, entry_time=started, pnl=pnl,
                                exit_time=exit_at if done_today else None,
                                exit_price=(650 + pnl / 100) if done_today else None)
            db.add(stock)
            await db.flush()
            stock_id = stock.id
        proof = {"status": "confirmed", "shares": 100, "cash": -65000, "stock_trade_id": stock_id,
                 "stock_fills": fills}
        await fly_store.create_session(SPY, yesterday, status="settled" if done_today else "shares_open",
                                       ticker="SPY", mode="alpaca_paper", expiry=yesterday,
                                       close_time=started, closed_time=exit_at if done_today else None,
                                       realized_pnl=190 if done_today else None,
                                       reconciliation={"expiry": proof})

    async def marks(symbols):
        return {"SPY": 653}
    monkeypatch.setattr(strategy_positions, "_marks", marks)
    asyncio.run(record_delivery())
    home = client.get(URL).json()["strategies"][SPY]
    sold, = home["closed_positions"]
    assert sold["symbol"] == "SPY" and sold["exit_price"] == 652
    assert sold["quantity"] == fills[1]["quantity"]
    assert sold["realized_pnl"] == home["realized_pnl"] == 2 * sold["quantity"]
    if done_today:
        assert home["positions"] == [] and home["unrealized_pnl"] == 0
    else:
        assert home["positions"][0]["quantity"] == 60 and home["unrealized_pnl"] == 180


@pytest.mark.parametrize("survivor", [None, "SPY", "SPY261201C00742000"])
def test_strategy_detail_skips_expired_options_at_close(client, monkeypatch, survivor):
    from sqlalchemy import select

    from app.db.models import TradeRecord
    from app.engine.manager import engine_manager
    from app.marketdata import facade

    symbol = "SPY261130P00722000"
    close = datetime.combine(SESSION_DATE, time(16), ET)
    path = f"/api/strategies/{SPY}"
    monkeypatch.setattr(engine_manager, "is_running", lambda key: key == SPY)

    async def quote(symbol):
        return {"last": 10}

    async def seed():
        async with base.session_scope() as db:
            for i, instrument in enumerate(filter(None, (survivor, symbol))):
                db.add(TradeRecord(strategy_key=SPY, symbol=instrument, status="open", side="buy",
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
