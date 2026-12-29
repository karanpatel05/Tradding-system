"""What the user is told to do about delivered QQQ shares goes by what the account holds.

Found by CODE REVIEWER on 2026-12-28: with both QQQ spreads one day can leave -100 shares and the other
+100. The account then holds none, yet every morning the app said "Buy them back" for one and "Sell them"
for the other. Following only one opens a real position."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

import pytest

from app.strategies.qqq_credit_spread import expiry, logic as L, store
from app.strategies.qqq_credit_spread.strategy import QqqCreditSpreadStrategy
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)
from tests.test_qqq_two_records import DAY, EDGE, MAIN, both_deliver, now, shares  # noqa: F401

pytestmark = [pytest.mark.usefixtures("armed"), pytest.mark.asyncio]
NEXT = datetime(2026, 12, 4, 9, 5, tzinfo=L.ET)
DO = re.compile(r"\b(Sell|Buy back) (\d+)")                    # the only words that send the user to trade


async def lot(key, n, day=DAY):
    sess = await store.create_session(key, day, status="shares_open")
    sess["data"]["expiry"] = {"shares": n, "booked_at": f"{day}T14:00:00+00:00"}
    await store.save(sess)


async def texts(state, at=NEXT) -> list[str]:
    """Everything the user reads: this morning's alert, the banner, and each lot in it."""
    state["alerts"].clear()
    expiry._account_seen = None
    await expiry.alert_open_shares(at)
    notice, = await QqqCreditSpreadStrategy().notices()
    alert, = [m for _, m in state["alerts"]]                    # one alert, never one for each lot
    return [alert, notice["text"], *(x["message"] for x in notice["data"]["lots"])]


async def test_opposite_lots_that_cancel_out_send_nobody_to_trade(broker):        # noqa: F811
    """The reviewer's case B, on two mornings in a row."""
    await lot(MAIN, -100)
    await lot(EDGE, 100)
    shares(broker, 0)
    for at in (NEXT, NEXT + timedelta(days=3)):
        for text in await texts(broker, at):
            assert not DO.search(text) and "nothing to buy or sell" in text, text
            assert "-100 from QQQ spread 2026-12-02, +100 from QQQ edge spread 2026-12-02; in all 0" in text


@pytest.mark.parametrize("lots, account, want", [
    ([(MAIN, 100)], 100, ("Sell", 100)), ([(MAIN, -100)], -100, ("Buy back", 100)),
    ([(EDGE, 100)], 100, ("Sell", 100)),
    ([(MAIN, 100), (EDGE, 100)], 200, ("Sell", 200)),            # once, for both together
    ([(MAIN, -100), (EDGE, -200)], -300, ("Buy back", 300)),
    ([(MAIN, 200), (EDGE, -100)], 100, ("Sell", 100)),
])
async def test_the_number_to_trade_is_the_net_of_all_days(broker, lots, account, want):   # noqa: F811
    for key, n in lots:
        await lot(key, n)
    shares(broker, account)
    for text in await texts(broker):
        assert {(do, int(n)) for do, n in DO.findall(text)} == {want}, text
        assert "unless you have already traded them or an order for them already works there" in text


@pytest.mark.parametrize("lots, account", [
    ([(MAIN, -100)], -200),              # range-edge's day was closed in part by hand and isn't a lot (reviewer, "NEW")
    ([(MAIN, -100), (EDGE, 100)], 100),  # one of the two was already traded
    ([(MAIN, 100)], 150),                # shares of the user's own
    ([(MAIN, 100)], -100), ([(MAIN, 100)], 99.5)])
async def test_when_the_numbers_differ_the_user_is_sent_to_look(broker, lots, account):   # noqa: F811
    for key, n in lots:
        await lot(key, n)
    shares(broker, account)
    for text in await texts(broker):
        assert not DO.search(text) and "check Alpaca before you buy or sell any" in text, text


@pytest.mark.parametrize("key", [MAIN, EDGE])
async def test_shares_already_gone_are_not_to_be_traded_again(broker, key):              # noqa: F811
    """Sold by hand, which isn't booked yet: the lot stays on the list, the account is flat."""
    await lot(key, 100)
    shares(broker, 0)
    for text in await texts(broker):
        assert not DO.search(text) and "there is nothing to buy or sell" in text, text


@pytest.mark.parametrize("answer", [None, {"message": "down"}, [{"symbol": "QQQ", "qty": "x"}]])
async def test_an_account_that_cant_be_read_is_never_taken_for_empty(broker, answer):     # noqa: F811
    await lot(MAIN, 100)
    broker["positions"] = answer
    for text in await texts(broker):
        assert not DO.search(text) and "nothing to buy or sell" not in text, text
        assert "check Alpaca before you buy or sell any" in text


async def test_the_delivery_alerts_and_the_saved_reasons(broker):                          # noqa: F811
    """Two days delivered in one pass: until both are booked the numbers differ. What is saved on the day
    names no trade, because it is still there when the account has changed."""
    await both_deliver(broker)
    for key in (MAIN, EDGE):
        reason = (await store.get_session(key, DAY))["reason"]
        assert reason.startswith("Broker confirmed delivery of -100 QQQ shares.") and not DO.search(reason)
        assert "check Alpaca" in reason
    for text in await texts(broker):
        assert {(do, int(n)) for do, n in DO.findall(text)} == {("Buy back", 200)}


async def test_the_evening_before_nothing_is_said_to_trade():
    """The runner's texts at 16:04 (one leg left, a pin) know only what may come."""
    for n in (100, -100):
        assert store.shares_advice(n) == store.shares_advice() and not DO.search(store.shares_advice(n))


async def test_open_pages_share_one_look_at_the_account(broker, monkeypatch):              # noqa: F811
    await lot(MAIN, 100)
    shares(broker, 100)
    asked, real = [], expiry.ac.request

    async def request(method, path, **kw):
        asked.append(path)
        return await real(method, path, **kw)
    monkeypatch.setattr(expiry.ac, "request", request)
    expiry._account_seen = None
    for _ in range(5):
        await QqqCreditSpreadStrategy().notices()
    assert asked == ["/v2/positions"]


async def test_a_slow_alpaca_holds_up_the_list_once_and_never_blanks_it(broker, monkeypatch):   # noqa: F811
    await lot(MAIN, 100)
    asked, real_wait = [], expiry.asyncio.wait_for

    async def never(*a, **kw):
        asked.append(1)
        await expiry.asyncio.Event().wait()

    async def soon(work, limit):
        assert limit <= 1.5
        return await real_wait(work, 0.01)
    monkeypatch.setattr(expiry.ac, "request", never)
    monkeypatch.setattr(expiry.asyncio, "wait_for", soon)
    for _ in range(3):
        notice, = await QqqCreditSpreadStrategy().notices()
        assert "check Alpaca before you buy or sell any" in notice["text"]
    assert asked == [1]


async def test_a_lot_the_user_closed_days_ago_beside_a_new_one(broker):                    # noqa: F811
    """The reviewer's case C: before Alpaca sells the new shares, and after."""
    await lot(EDGE, -100, DAY - timedelta(days=2))
    await lot(MAIN, 100)
    for account, want in ((100, "check Alpaca before you buy or sell any"), (0, "nothing to buy or sell")):
        shares(broker, account)
        for text in await texts(broker, NEXT + timedelta(days=0 if account else 3)):
            assert not DO.search(text) and want in text, text


async def test_without_open_shares_the_account_isnt_asked(broker, monkeypatch):            # noqa: F811
    async def request(*a, **kw):
        raise AssertionError("asked")
    monkeypatch.setattr(expiry.ac, "request", request)
    assert await QqqCreditSpreadStrategy().notices() == []
    await expiry.alert_open_shares(NEXT)
