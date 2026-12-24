"""ADR-0027: the XSP full backtest trades half days with the live rules: the session's
own close from the shared calendar, 60 minutes minimum, the settle bar at close - 5,
stops watched until the close."""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta

import pytest

from scripts import xsp_full_bt as bt
from scripts import xsp_full_bt_data as data

ET = bt.ET


def _spot(day: date, close: time, open_=600.2) -> list[dict]:
    t = datetime.combine(day, time(9, 30), tzinfo=ET)
    end = datetime.combine(day, close, tzinfo=ET)
    out = []
    while t < end:
        out.append({"t": t, "o": open_, "h": open_ + 1, "l": open_ - 1, "c": open_ + 0.3})
        t += timedelta(minutes=5)
    return out


def _bar(t: datetime, px: float, high: float | None = None) -> dict:
    return {"time": int(t.timestamp() * 1000), "open": px, "high": high or px,
            "low": px, "close": px}


@pytest.fixture
def day_files(tmp_path, monkeypatch):
    monkeypatch.setattr(bt, "SETTLE_STORE", tmp_path / "settle.json")
    monkeypatch.setattr(bt, "OLD_CACHE", tmp_path / "old")
    monkeypatch.setattr(bt, "OUT", tmp_path / "out")

    def write(day: date, close: time, stop_at: time | None = None):
        k = 600
        syms = data.leg_symbols(day, k)
        t945 = datetime.combine(day, time(9, 45), tzinfo=ET)
        prices = {"short_call": 2.0, "short_put": 2.0, "long_call": 0.3, "long_put": 0.3}
        contracts = {}
        for role, sym in syms.items():
            bars = [_bar(t945, prices[role])]
            if role == "short_put" and stop_at is not None:
                bars.append(_bar(datetime.combine(day, stop_at, tzinfo=ET), 2.0, high=3.5))
            contracts[sym] = {"5m": bars}
        path = tmp_path / f"{day:%Y%m%d}.json"
        path.write_text(json.dumps({"contracts": contracts}))
        monkeypatch.setattr(bt, "day_file", lambda d: path if d == day.isoformat() else None)
        return {day.isoformat(): _spot(day, close)}
    return write


def test_the_close_comes_from_the_shared_calendar():
    assert bt.session_close("2026-12-24").time() == time(13, 0)
    assert bt.session_close("2026-12-23").time() == time(16, 0)
    assert bt.session_close("2026-12-25") is None


def test_a_half_day_is_traded_and_settles_on_the_12_55_bar(day_files):
    day = date(2026, 12, 24)
    spot = day_files(day, time(13, 0))
    row, = bt.prepare(spot, carry_minutes=0)
    assert row["status"] == "ready", row.get("reason")
    assert row["close_et"] == "13:00" and row["half_day"] is True
    assert row["settle"] == spot[day.isoformat()][-1]["c"]      # the 12:55 bar's close
    assert row["settle_src"] == "IBKR settle-bar close"


def test_stops_are_watched_until_the_half_day_close_only(day_files):
    day = date(2026, 12, 24)
    inside = bt.simulate(bt.prepare(day_files(day, time(13, 0), stop_at=time(12, 50)),
                                    0)[0], 0.0, 1.0, False)
    assert inside["stops"]["short_put"]["time"] == "12:50"
    after = bt.prepare(day_files(day, time(13, 0), stop_at=time(13, 10)), 0)[0]
    assert all(b["t"].time() < time(13, 0) for b in after["legs"]["short_put"]["bars"])
    assert "short_put" not in bt.simulate(after, 0.0, 1.0, False)["stops"]


def test_a_normal_day_still_settles_on_the_15_55_bar(day_files):
    day = date(2026, 12, 23)
    spot = day_files(day, time(16, 0))
    row, = bt.prepare(spot, 0)
    assert row["status"] == "ready" and row["close_et"] == "16:00" and not row["half_day"]
    assert row["settle"] == spot[day.isoformat()][-1]["c"]


def test_a_day_the_exchange_is_closed_is_a_rule_skip(day_files):
    day = date(2026, 12, 25)
    row, = bt.prepare({day.isoformat(): _spot(day, time(16, 0))}, 0)
    assert row["status"] == "skip" and row["kind"] == "rule"
    assert "not an NYSE trading day" in row["reason"]


def test_the_live_minimum_is_60_minutes():
    assert bt.MIN_MINUTES == 60
