"""scripts.refresh_xsp_backtest: adds each complete XSP session after the stored spot's
last day (bars from the running app, official settlement = SPX close / 10), never fills a
gap, writes atomically, honours the lock, and publishes through the report builder.
No network: a mock app, a fake calendar, stubbed option fetch and rebuild."""
from __future__ import annotations

import fcntl
import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from scripts import refresh_xsp_backtest as R
from scripts import xsp_full_bt_data as data

ET, CT = ZoneInfo("America/New_York"), ZoneInfo("America/Chicago")


def _bars(day: date, start="09:30", end="16:00", *, skip=(), extra_after_close=True):
    """5-minute bars from start up to (not including) end, ET, as the app serves them."""
    t = datetime.combine(day, datetime.strptime(start, "%H:%M").time(), ET)
    stop = datetime.combine(day, datetime.strptime(end, "%H:%M").time(), ET)
    out = []
    while t < stop + (timedelta(minutes=30) if extra_after_close else timedelta(0)):
        if t.strftime("%H:%M") not in skip:
            px = 700.0 + (t.hour - 9) * 0.5
            out.append({"time": int(t.timestamp() * 1000), "open": px, "high": px + 0.2,
                        "low": px - 0.2, "close": px + 0.1, "volume": 0.0})
        t += timedelta(minutes=5)
    return out


def _session(day: date, close="16:00"):
    return {"date": day.isoformat(), "open": "09:30", "close": close}


@pytest.fixture
def root(tmp_path, monkeypatch):
    """A private data root with a two-day seed export (IBKR format, US/Central)."""
    out = tmp_path / "xsp_full_bt"
    monkeypatch.setattr(data, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(data, "OUT", out)
    monkeypatch.setattr(data, "SPOT_STORE", out / "spot_5m.csv")
    monkeypatch.setattr(data, "SETTLE_STORE", out / "settle.json")
    seed = tmp_path / "seed.csv"
    lines = ["# IBKR export", "", "datetime,open,high,low,close,volume"]
    for d in (date(2026, 12, 1), date(2026, 12, 2)):
        for b in _bars(d, extra_after_close=False):
            t = datetime.fromtimestamp(b["time"] / 1000, ET).astimezone(CT)
            lines.append(f"{t:%Y-%m-%d %H:%M:%S},{b['open']},{b['high']},{b['low']},{b['close']},0.0")
    seed.write_text("\n".join(lines) + "\n")
    monkeypatch.setattr(data, "SEED_CSV", seed)
    out.mkdir(parents=True)                       # the seed days are already settled
    (out / "settle.json").write_text(json.dumps({"2026-12-01": 740.42, "2026-12-02": 740.126}))
    return tmp_path


def _app(xsp_bars, spx_closes):
    def handler(req: httpx.Request):
        sym = req.url.params["symbol"]
        if sym == "XSP":
            return httpx.Response(200, json={"bars": xsp_bars, "source": "tastytrade"})
        bars = [{"time": int(datetime.combine(d, datetime.min.time(), timezone.utc)
                             .timestamp() * 1000), "close": c} for d, c in spx_closes.items()]
        return httpx.Response(200, json={"bars": bars})
    return httpx.Client(base_url="http://app", transport=httpx.MockTransport(handler))


def _calendar(monkeypatch, sessions):
    def fake(_client, start, end):
        return [s for s in sessions if start <= date.fromisoformat(s["date"]) <= end]
    monkeypatch.setattr(R, "_exchange_sessions", fake)


def test_session_bars_keeps_the_regular_session_and_rejects_incomplete_days():
    d = date(2026, 12, 3)
    bars, why = R.session_bars(_bars(d), _session(d))
    assert why == "" and len(bars) == 78
    assert bars[0]["t"].strftime("%H:%M") == "09:30" and bars[-1]["t"].strftime("%H:%M") == "15:55"
    assert R.session_bars(_bars(d, skip=("09:45",)), _session(d))[0] is None
    none, why = R.session_bars(_bars(d, end="13:05", extra_after_close=False), _session(d))
    assert none is None and "before the 16:00 close" in why
    half, why = R.session_bars(_bars(d, end="13:00"), _session(d, close="13:00"))
    assert why == "" and half[-1]["t"].strftime("%H:%M") == "12:55"      # early close
    assert R.session_bars([], _session(d))[0] is None


def test_daily_settles_are_spx_close_over_ten_by_session_date():
    t = int(datetime(2026, 12, 4, tzinfo=timezone.utc).timestamp() * 1000)
    assert R.daily_settles([{"time": t, "close": 7297.07}]) == {"2026-12-04": 729.707}


def test_refresh_adds_complete_days_in_order_and_stops_at_a_gap(root, monkeypatch):
    d3, d4, d7 = date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 7)
    _calendar(monkeypatch, [_session(d3), _session(d4), _session(d7)])
    # 12-04 is incomplete; 12-07 is complete but must wait behind the gap.
    xsp = _bars(d3) + _bars(d4, end="11:00", extra_after_close=False) + _bars(d7)
    calls = []
    done = R.refresh(d7, None, app_client=_app(xsp, {d3: 7405.98, d4: 7297.07, d7: 7222.54}),
                     rebuild=lambda out: calls.append(("rebuild", out)),
                     fetch=lambda: calls.append(("fetch",)))
    assert done is False                                    # 12-07 not published yet
    spot = data.load_spot()
    assert sorted(spot) == ["2026-12-01", "2026-12-02", "2026-12-03"]   # no gap filled
    assert len(spot["2026-12-03"]) == 78
    # Stored in the export's format: US/Central timestamps (09:30 ET = 08:30 CT).
    assert "2026-12-03 08:30:00," in data.SPOT_STORE.read_text()
    settles = json.loads(data.SETTLE_STORE.read_text())
    assert settles["2026-12-03"] == pytest.approx(740.598)
    assert "2026-12-07" not in settles                      # only stored days get one
    assert calls == [("fetch",), ("rebuild", data.OUT)]
    # The next run, with 12-04 complete, adds 12-04 and 12-07 and reports complete.
    xsp = _bars(d3) + _bars(d4) + _bars(d7)
    calls.clear()
    done = R.refresh(d7, None, app_client=_app(xsp, {d3: 7405.98, d4: 7297.07, d7: 7222.54}),
                     rebuild=lambda out: calls.append(("rebuild",)), fetch=lambda: None)
    assert done is True and calls == [("rebuild",)]
    assert sorted(data.load_spot())[-2:] == ["2026-12-04", "2026-12-07"]


def test_dry_run_writes_nothing(root, monkeypatch):
    d3 = date(2026, 12, 3)
    _calendar(monkeypatch, [_session(d3)])
    calls = []
    done = R.refresh(d3, None, app_client=_app(_bars(d3), {d3: 7405.98}), dry_run=True,
                     rebuild=lambda out: calls.append("rebuild"), fetch=lambda: calls.append("fetch"))
    assert done is True and calls == []
    assert not data.SPOT_STORE.exists()
    assert sorted(json.loads(data.SETTLE_STORE.read_text())) == ["2026-12-01", "2026-12-02"]


def test_nothing_new_returns_complete_without_calling_the_app(root, monkeypatch):
    _calendar(monkeypatch, [])

    def boom(req):
        raise AssertionError("the app must not be called")
    client = httpx.Client(base_url="http://app", transport=httpx.MockTransport(boom))
    assert R.refresh(date(2026, 12, 2), None, app_client=client,
                     rebuild=lambda out: None, fetch=lambda: None) is True


def test_a_second_refresh_waits_for_the_lock(root, monkeypatch):
    _calendar(monkeypatch, [_session(date(2026, 12, 3))])
    data.OUT.mkdir(parents=True, exist_ok=True)
    with (data.OUT / ".refresh.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert R.refresh(date(2026, 12, 3), None, app_client=_app([], {}),
                         rebuild=lambda out: None, fetch=lambda: None) is False


def test_a_missing_settlement_is_never_invented(root, monkeypatch):
    d3 = date(2026, 12, 3)
    _calendar(monkeypatch, [_session(d3)])
    done = R.refresh(d3, None, app_client=_app(_bars(d3), {}), rebuild=lambda out: None,
                     fetch=lambda: None)
    assert done is False                                   # retried until the close exists
    assert "2026-12-03" not in json.loads(data.SETTLE_STORE.read_text())
    # A later run (no new session) fills it from the SPX close and republishes.
    calls = []
    done = R.refresh(d3, None, app_client=_app(_bars(d3), {d3: 7405.98}),
                     rebuild=lambda out: calls.append("rebuild"), fetch=lambda: None)
    assert done is True and calls == ["rebuild"]
    assert json.loads(data.SETTLE_STORE.read_text())["2026-12-03"] == pytest.approx(740.598)


def test_the_store_is_read_at_call_time(root):
    assert data.spot_csv() == data.SEED_CSV
    R.append_spot(data.SPOT_STORE, data.SEED_CSV, [])
    assert data.spot_csv() == data.SPOT_STORE
    assert sorted(data.load_spot()) == ["2026-12-01", "2026-12-02"]
