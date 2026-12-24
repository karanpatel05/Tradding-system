"""The ledger's order history (ledger._cached_history): one full read per process, then
only the recent tail, merged by id, so no read grows with the account's history and
results equal a full re-read. Mocked Alpaca HTTP honouring ``after``/``until``."""
import bisect
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.broker import alpaca_client as ac
from app.broker import ledger
from app.config import get_settings

T0 = datetime(2026, 1, 2, 14, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PK")
    monkeypatch.setattr(s, "apca_api_secret_key", "sk")
    monkeypatch.setattr(s, "apca_api_base_url", "https://paper-api.alpaca.markets")


def _iso(t):
    return t.isoformat().replace("+00:00", "Z")


class FakeAlpaca:
    """GET /v2/orders over ``self.orders`` (newest first, limit, after/until exclusive)."""

    def __init__(self, orders):
        self.orders = orders
        self.calls: list[dict] = []

    def __call__(self, req):
        p = dict(req.url.params)
        self.calls.append(p)
        rows = sorted(self.orders, key=lambda o: o["submitted_at"], reverse=True)
        if p.get("after"):
            a = datetime.fromisoformat(p["after"].replace("Z", "+00:00"))
            rows = [o for o in rows if datetime.fromisoformat(o["submitted_at"].replace("Z", "+00:00")) > a]
        if p.get("until"):
            u = datetime.fromisoformat(p["until"].replace("Z", "+00:00"))
            rows = [o for o in rows if datetime.fromisoformat(o["submitted_at"].replace("Z", "+00:00")) < u]
        return httpx.Response(200, json=rows[:int(p.get("limit", 500))])


def _mock(monkeypatch, fake):
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(fake)
        return real(*a, **kw)
    monkeypatch.setattr(ac.httpx, "AsyncClient", factory)


def _order(i, *, status="filled", tagged=True, at=None, sym="AAPL", side="buy", qty=1):
    return {"id": f"o{i}", "client_order_id": f"tsys-x-{i}" if tagged else f"other-{i}",
            "symbol": sym, "side": side, "qty": str(qty),
            "filled_qty": str(qty if status == "filled" else 0), "status": status,
            "submitted_at": _iso(at or T0 + timedelta(minutes=i)), "legs": None}


@pytest.mark.asyncio
async def test_more_than_ten_thousand_orders_read_in_full(monkeypatch):
    """The old 20-page cap (10,000 parents) failed every ledger read past it."""
    orders = [_order(i, tagged=i % 3 != 0) for i in range(10_250)]
    fake = FakeAlpaca(orders)
    _mock(monkeypatch, fake)
    out = await ledger.app_orders("all")
    assert len(out) == sum(1 for i in range(10_250) if i % 3 != 0)
    assert len(fake.calls) == 21                      # 20 full pages + the short last one
    assert out[0]["id"] == "o10249"                   # newest first, as before
    nets = await ledger.app_net_positions(include_expired=True)
    assert nets == {"AAPL": len(out)}


@pytest.mark.asyncio
async def test_later_reads_fetch_only_the_tail_and_equal_a_full_read(monkeypatch):
    orders = [_order(i) for i in range(1200)] + [_order(5000, status="new", at=T0 + timedelta(days=3))]
    fake = FakeAlpaca(orders)
    _mock(monkeypatch, fake)
    first = await ledger.app_orders("all")
    n_full = len(fake.calls)
    # The open order fills and a new order arrives; nothing old changes.
    orders[-1] = {**orders[-1], "status": "filled", "filled_qty": "1"}
    orders.append(_order(5001, at=T0 + timedelta(days=3, hours=1)))
    second = await ledger.app_orders("all")
    tail = fake.calls[n_full:]
    assert len(tail) == 1 and tail[0]["after"]        # one page, bounded by ``after``
    ledger.reset_history_cache()
    full = await ledger.app_orders("all")
    assert second == full
    assert len(second) == len(first) + 1
    assert next(o for o in second if o["id"] == "o5000")["status"] == "filled"


@pytest.mark.asyncio
async def test_an_old_open_order_keeps_the_window_open(monkeypatch):
    """A GTC order still working weeks later must stay fresh: the boundary is the oldest
    order that can still change, not a fixed number of days."""
    old_open = _order(1, status="new", at=T0)
    orders = [old_open] + [_order(i, at=T0 + timedelta(days=30, minutes=i)) for i in range(2, 50)]
    fake = FakeAlpaca(orders)
    _mock(monkeypatch, fake)
    await ledger.app_orders("all")
    orders[0] = {**old_open, "status": "filled", "filled_qty": "1"}
    again = await ledger.app_orders("all")
    assert next(o for o in again if o["id"] == "o1")["status"] == "filled"
    after = datetime.fromisoformat(fake.calls[-1]["after"])
    assert after < T0


@pytest.mark.asyncio
async def test_callers_get_copies(monkeypatch):
    """Mutating a returned OLD final order (outside the re-read tail) must not change
    what the next read returns."""
    orders = [_order(1, at=T0)] + [_order(i, at=T0 + timedelta(days=30, minutes=i)) for i in range(2, 9)]
    _mock(monkeypatch, FakeAlpaca(orders))
    out = await ledger.app_orders("all")
    old = next(o for o in out if o["id"] == "o1")
    old["status"] = "mutated"
    old["legs"] = [{"id": "x"}]
    again = next(o for o in await ledger.app_orders("all") if o["id"] == "o1")
    assert again["status"] == "filled" and again["legs"] is None


@pytest.mark.asyncio
async def test_broker_closes_are_cached_with_the_app_orders(monkeypatch):
    close = {**_order(9, tagged=False), "origin": "broker", "broker_reason": "options_expiration"}
    fake = FakeAlpaca([_order(1), close, _order(2, tagged=False)])
    _mock(monkeypatch, fake)
    for _ in range(2):
        closes: list[dict] = []
        out = await ledger.app_orders("all", broker_closes=closes)
        assert [o["id"] for o in out] == ["o1"] and [c["id"] for c in closes] == ["o9"]


@pytest.mark.asyncio
async def test_a_failed_first_read_leaves_nothing_cached(monkeypatch):
    calls = {"n": 0}

    def flaky(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500, json={"message": "down"})
        return FakeAlpaca([_order(1)])(req)
    _mock(monkeypatch, flaky)
    with pytest.raises(ac.AlpacaError):
        await ledger.app_orders("all")
    out = await ledger.app_orders("all")
    assert [o["id"] for o in out] == ["o1"]


@pytest.mark.asyncio
async def test_open_status_reads_bypass_the_cache(monkeypatch):
    fake = FakeAlpaca([_order(1, status="new")])
    _mock(monkeypatch, fake)
    await ledger.app_orders("open")
    await ledger.app_orders("open")
    assert [c["status"] for c in fake.calls] == ["open", "open"]
    assert not any(c.get("after") for c in fake.calls)


@pytest.mark.asyncio
async def test_new_credentials_start_a_full_read(monkeypatch):
    fake = FakeAlpaca([_order(1)])
    _mock(monkeypatch, fake)
    await ledger.app_orders("all")
    monkeypatch.setattr(get_settings(), "apca_api_key_id", "PK2")
    fake.orders = [_order(7)]
    assert [o["id"] for o in await ledger.app_orders("all")] == ["o7"]
    assert "after" not in fake.calls[-1]


@pytest.mark.asyncio
async def test_same_second_orders_sort_by_time_not_text(monkeypatch):
    """'...:00Z' sorts after '...:00.5Z' as text; by time it is older."""
    a = {**_order(1), "submitted_at": "2026-01-02T14:00:00Z"}
    b = {**_order(2), "submitted_at": "2026-01-02T14:00:00.5Z"}
    _mock(monkeypatch, lambda req: httpx.Response(200, json=[b, a]))
    assert [o["id"] for o in await ledger.app_orders("all")] == ["o2", "o1"]


class FastAlpaca:
    """FakeAlpaca for very large histories: pre-sorted, bisect on until/after."""

    def __init__(self, orders):
        self.rows = sorted(orders, key=lambda o: o["submitted_at"], reverse=True)
        self.keys = [-datetime.fromisoformat(o["submitted_at"].replace("Z", "+00:00")).timestamp()
                     for o in self.rows]
        self.calls = 0

    def __call__(self, req):
        p = dict(req.url.params)
        self.calls += 1
        lo, hi = 0, len(self.rows)
        if p.get("until"):
            u = -datetime.fromisoformat(p["until"].replace("Z", "+00:00")).timestamp()
            lo = bisect.bisect_right(self.keys, u)
        if p.get("after"):
            a = -datetime.fromisoformat(p["after"].replace("Z", "+00:00")).timestamp()
            hi = bisect.bisect_left(self.keys, a)
        n = int(p.get("limit", 500))
        return httpx.Response(200, json=self.rows[lo:min(hi, lo + n)])


@pytest.mark.asyncio
async def test_well_over_a_hundred_thousand_orders_have_no_limit(monkeypatch, caplog):
    """User decision: no fixed cap. 120,250 parents read in full (241 pages)."""
    n = 120_250
    orders = [{"id": f"o{i}", "client_order_id": f"tsys-x-{i}", "symbol": "AAPL", "side": "buy",
               "qty": "1", "filled_qty": "1", "status": "filled",
               "submitted_at": _iso(T0 + timedelta(minutes=i)), "legs": None} for i in range(n)]
    fake = FastAlpaca(orders)
    _mock(monkeypatch, fake)
    with caplog.at_level("INFO", logger="trading.broker.ledger"):
        out = await ledger.app_orders("all")
    assert len(out) == n and fake.calls == 241
    assert out[0]["id"] == f"o{n - 1}" and out[-1]["id"] == "o0"
    assert "241 pages" in caplog.text                     # logged at the first full read
    calls = fake.calls
    assert len(await ledger.app_orders("all")) == n
    assert fake.calls - calls <= 3            # later reads: the last day's ~1,440 only


@pytest.mark.asyncio
async def test_an_exact_multiple_of_the_page_ends_on_the_empty_page(monkeypatch):
    """1,500 orders: three full pages, then an empty one ends the read (not a fault)."""
    fake = FakeAlpaca([_order(i) for i in range(1500)])
    _mock(monkeypatch, fake)
    assert len(await ledger.app_orders("all")) == 1500
    assert len(fake.calls) == 4


@pytest.mark.asyncio
async def test_a_cursor_that_does_not_move_back_fails_closed(monkeypatch):
    """A reply ignoring ``until`` with ever-new ids but no older timestamps."""
    monkeypatch.setattr(ledger, "_PAGE", 2)
    n = {"i": 0}

    def forward(req):
        n["i"] += 1
        if n["i"] > 50:                                   # a missing guard: fail, don't hang
            return httpx.Response(500, json={"message": "test: paging never stopped"})
        t = T0 + timedelta(minutes=n["i"])
        return httpx.Response(200, json=[_order(2 * n["i"], at=t), _order(2 * n["i"] + 1, at=t)])
    _mock(monkeypatch, forward)
    with pytest.raises(ledger.LedgerIncomplete):
        await ledger.app_orders("all")
    assert n["i"] == 2


def _bracket(i, at, leg_status):
    p = _order(i, status="filled", at=at)
    p["order_class"] = "bracket"
    leg = _order(i * 100, status=leg_status, at=at)
    leg["client_order_id"] = f"alpaca-generated-{i}"
    p["legs"] = [leg]
    return p


@pytest.mark.asyncio
async def test_old_bracket_with_held_leg_stays_fresh_and_cancellable(monkeypatch):
    """CODE REVIEWER's probe: a filled parent is not final while a leg can change."""
    orders = [_bracket(1, T0, "held")] + [_order(i, at=T0 + timedelta(days=20, minutes=i)) for i in range(2, 60)]
    _mock(monkeypatch, FakeAlpaca(orders))
    await ledger.app_orders("all")
    _, ids = await ledger.app_open_orders()
    assert "o100" in ids                                  # held leg cancellable
    orders[0] = _bracket(1, T0, "filled")                 # the stop leg fills weeks later
    again = await ledger.app_orders("all")
    assert next(o for o in again if o["id"] == "o1")["legs"][0]["status"] == "filled"
    _, ids2 = await ledger.app_open_orders()
    assert "o100" not in ids2


@pytest.mark.asyncio
async def test_done_for_day_is_not_final(monkeypatch):
    """CODE REVIEWER's probe: done_for_day can resume, so it stays in the read window."""
    orders = [_order(1, status="done_for_day", at=T0)] + [_order(i, at=T0 + timedelta(days=10, minutes=i)) for i in range(2, 30)]
    _mock(monkeypatch, FakeAlpaca(orders))
    await ledger.app_orders("all")
    orders[0] = {**orders[0], "status": "filled", "filled_qty": "1"}
    again = await ledger.app_orders("all")
    assert next(o for o in again if o["id"] == "o1")["status"] == "filled"


@pytest.mark.asyncio
async def test_open_orders_are_copies_too(monkeypatch):
    """app_open_orders walks the cache without copying it all, but hands out copies."""
    orders = [_order(1, status="new", at=T0)] + [_order(i, at=T0 + timedelta(days=2, minutes=i)) for i in range(2, 6)]
    _mock(monkeypatch, FakeAlpaca(orders))
    open_orders, ids = await ledger.app_open_orders()
    assert ids == {"o1"}
    assert open_orders[0] is not ledger._history.orders["o1"]       # never the cached dict
    open_orders[0]["status"] = "mutated"
    assert (await ledger.app_open_orders())[0][0]["status"] == "new"


def _broker_close(day_iso: str, status: str = "done_for_day") -> dict:
    return {"id": f"bc-{day_iso}", "origin": "broker", "broker_reason": "options_expiration",
            "client_order_id": "x", "status": status,
            "submitted_at": f"{day_iso}T19:45:00Z", "legs": []}


def test_an_old_broker_expiration_close_is_never_still_open():
    """12-23: Alpaca's 12-02 expiration close on the live account (from the stopped
    spreadlive daemon) has a status outside FINAL_STATUSES, and kept every history read
    paging from 12-02. Its options expired: it can't change, so it isn't "live"."""
    from app.broker import ledger
    cache = ledger._HistoryCache()
    cache.put(_broker_close("2026-12-02"))
    assert cache.live == set()


def test_todays_broker_expiration_close_can_still_change():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.broker import ledger
    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    cache = ledger._HistoryCache()
    order = _broker_close(today)
    order["submitted_at"] = datetime.now(ZoneInfo("America/New_York")).isoformat()
    cache.put(order)
    assert cache.live == {order["id"]}


def test_an_old_app_order_still_open_stays_live():
    """Only Alpaca's own expiration closes are settled by date; an app order is not."""
    from app.broker import ledger
    cache = ledger._HistoryCache()
    cache.put({"id": "a1", "client_order_id": "tsys-xsp_iron_fly-1", "status": "new",
               "submitted_at": "2026-12-02T15:00:00Z", "legs": []})
    assert cache.live == {"a1"}
