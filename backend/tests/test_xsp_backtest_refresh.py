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


# --- the settlement window, a failed rebuild, the installed job ------------------------
class _Clock:
    def __init__(self, start):
        self.t = start

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += timedelta(seconds=s)


def _schedule(monkeypatch, start, *, scheduled=True, close="16:00", complete=True):
    clock = _Clock(start)
    _calendar(monkeypatch, [_session(start.date(), close)])
    calls = []

    def refresh_fn(through, _cal, **kw):
        calls.append((through, clock.now()))
        return complete
    R.refresh_after_close(refresh_fn, None, scheduled=scheduled, now_fn=clock.now,
                          sleep_fn=clock.sleep)
    return calls


def test_a_start_inside_the_settlement_window_does_nothing_until_close_plus_75(monkeypatch):
    d = date(2026, 12, 9)
    calls = _schedule(monkeypatch, datetime.combine(d, datetime.min.time(), ET).replace(hour=16, minute=30))
    # No catch-up at 16:30: the only work is today's publish, at 17:15 or later.
    assert len(calls) == 1
    through, at_ = calls[0]
    assert through == d and at_ >= datetime.combine(d, datetime.min.time(), ET).replace(hour=17, minute=15)


def test_a_manual_run_inside_the_window_refuses(monkeypatch):
    d = date(2026, 12, 9)
    start = datetime.combine(d, datetime.min.time(), ET).replace(hour=15, minute=57)
    assert _schedule(monkeypatch, start, scheduled=False) == []


def test_a_morning_start_catches_up_then_publishes_after_the_window(monkeypatch):
    d = date(2026, 12, 9)
    calls = _schedule(monkeypatch, datetime.combine(d, datetime.min.time(), ET).replace(hour=6, minute=15))
    assert [c[0] for c in calls] == [d - timedelta(days=1), d]
    assert calls[0][1].hour == 6                                         # catch-up right away
    assert calls[1][1] >= datetime.combine(d, datetime.min.time(), ET).replace(hour=17, minute=15)


def test_no_catch_up_close_to_the_window_and_early_closes_shift_it(monkeypatch):
    d = date(2026, 11, 27)
    start = datetime.combine(d, datetime.min.time(), ET).replace(hour=12, minute=50)
    calls = _schedule(monkeypatch, start, close="13:00")                 # half day
    assert [c[0] for c in calls] == [d]
    assert calls[0][1] >= datetime.combine(d, datetime.min.time(), ET).replace(hour=14, minute=15)


def test_a_failed_rebuild_is_republished_by_the_next_run(root, monkeypatch):
    d3 = date(2026, 12, 3)
    _calendar(monkeypatch, [_session(d3)])

    def broken(out):
        raise RuntimeError("alpaca 500 during the fetch")
    with pytest.raises(RuntimeError):
        R.refresh(d3, None, app_client=_app(_bars(d3), {d3: 7405.98}), rebuild=broken,
                  fetch=lambda: None)
    assert "2026-12-03" in data.load_spot()                 # stored, but not published
    assert not (data.OUT / "published.json").exists()
    calls = []

    def boom(req):
        raise AssertionError("no new day: the app isn't needed to republish")
    client = httpx.Client(base_url="http://app", transport=httpx.MockTransport(boom))
    assert R.refresh(d3, None, app_client=client, rebuild=lambda out: calls.append("rebuild"),
                     fetch=lambda: calls.append("fetch")) is True
    assert calls == ["fetch", "rebuild"]
    assert json.loads((data.OUT / "published.json").read_text()) == {"through": "2026-12-03"}
    # And then it's quiet.
    assert R.refresh(d3, None, app_client=client, rebuild=lambda out: calls.append("again"),
                     fetch=lambda: None) is True and "again" not in calls


def test_the_installed_job_starts_in_the_morning_with_the_served_data_folder(tmp_path):
    from scripts import install_xsp_backtest_refresh as I
    p = I.build_plist(python=tmp_path / "py", workdir=tmp_path / "live", cache=tmp_path / "cache",
                      logs=tmp_path / "logs")
    assert p["Label"] == "com.tradingsystem.xsp-backtest-refresh"
    assert p["ProgramArguments"][-2:] == ["scripts.refresh_xsp_backtest", "--scheduled"]
    assert p["StartCalendarInterval"] == {"Hour": 6, "Minute": 15}
    assert p["EnvironmentVariables"] == {"HISTORY_CACHE_DIR": str(tmp_path / "cache"),
                                         "PYTHONDONTWRITEBYTECODE": "1"}
    assert "DATABASE_URL" not in p["EnvironmentVariables"]
    assert p["KeepAlive"] == {"SuccessfulExit": False} and p["ThrottleInterval"] == 1800


def _at(d, hh, mm):
    return datetime.combine(d, datetime.min.time(), ET).replace(hour=hh, minute=mm)


def test_a_restart_during_the_entry_and_market_hours_does_no_work(monkeypatch):
    # e.g. KeepAlive restarting a crash at 09:46: no app or Alpaca work until close + 75.
    d = date(2026, 12, 9)
    calls = _schedule(monkeypatch, _at(d, 9, 46))
    assert len(calls) == 1 and calls[0][0] == d and calls[0][1] >= _at(d, 17, 15)
    for hh, mm in ((9, 25), (11, 0), (14, 30)):
        calls = _schedule(monkeypatch, _at(d, hh, mm))
        assert all(c[1] >= _at(d, 17, 15) for c in calls) and len(calls) == 1
    assert _schedule(monkeypatch, _at(d, 9, 46), scheduled=False) == []     # manual: refuses


def test_an_incomplete_session_exits_cleanly_for_the_next_run_to_retry(monkeypatch, capsys):
    d = date(2026, 12, 9)
    calls = _schedule(monkeypatch, _at(d, 18, 0), complete=False)            # no exception
    assert [c[0] for c in calls] == [d]
    assert "not complete yet" in capsys.readouterr().out


def test_a_market_hours_restart_does_not_even_read_the_calendar(monkeypatch):
    d = date(2026, 12, 9)
    clock = _Clock(_at(d, 9, 46))
    reads = []

    def fake(_client, start, end):
        reads.append(clock.now())
        return [_session(d)]
    monkeypatch.setattr(R, "_exchange_sessions", fake)
    calls = []
    R.refresh_after_close(lambda through, _c: calls.append(clock.now()) or True, None,
                          scheduled=True, now_fn=clock.now, sleep_fn=clock.sleep)
    assert reads and all(r >= _at(d, 14, 15) for r in reads)         # nothing before 14:15
    assert calls and all(c >= _at(d, 17, 15) for c in calls)
    reads.clear()
    clock.t = _at(d, 10, 0)
    R.refresh_after_close(lambda *a: True, None, scheduled=False, now_fn=clock.now,
                          sleep_fn=clock.sleep)
    assert reads == []                                                  # manual: refuses, no read


# --- deferral within an hour of the open (CODE REVIEWER on #90) --------------------------
def test_no_work_from_an_hour_before_the_open(monkeypatch):
    d = date(2026, 12, 9)
    for hh, mm in ((8, 30), (8, 45), (9, 15), (9, 19)):        # retries / restarts pre-open
        calls = _schedule(monkeypatch, _at(d, hh, mm))
        assert len(calls) == 1 and calls[0][1] >= _at(d, 17, 15), (hh, mm)
    calls = _schedule(monkeypatch, _at(d, 8, 25))              # before 08:30: catch-up runs
    assert [c[0] for c in calls] == [d - timedelta(days=1), d]
    assert _schedule(monkeypatch, _at(d, 9, 10), scheduled=False) == []    # manual: deferred


def test_the_catch_up_is_given_the_window_start(monkeypatch):
    d = date(2026, 12, 9)
    clock = _Clock(_at(d, 6, 15))
    _calendar(monkeypatch, [_session(d)])
    seen = []

    def refresh_fn(through, _cal, **kw):
        seen.append((through, kw.get("not_after")))
        return True
    R.refresh_after_close(refresh_fn, None, scheduled=True, now_fn=clock.now,
                          sleep_fn=clock.sleep)
    assert seen[0] == (d - timedelta(days=1), _at(d, 8, 30))
    assert seen[1] == (d, None)                                  # the publish has no limit


def test_a_late_catch_up_defers_before_any_read_or_write(root, monkeypatch):
    d3 = date(2026, 12, 3)
    _calendar(monkeypatch, [_session(d3)])

    def boom(req):
        raise AssertionError("no app read once deferred")
    client = httpx.Client(base_url="http://app", transport=httpx.MockTransport(boom))
    limit = datetime(2026, 12, 4, 8, 30, tzinfo=ET)
    with pytest.raises(R.Deferred):
        R.refresh(d3, None, app_client=client, rebuild=lambda out: None, fetch=lambda: None,
                  not_after=limit, now_fn=lambda: limit)
    assert not data.SPOT_STORE.exists()


def test_a_catch_up_that_reaches_the_window_mid_run_stops_and_writes_nothing(root, monkeypatch):
    d3 = date(2026, 12, 3)
    _calendar(monkeypatch, [_session(d3)])
    limit = datetime(2026, 12, 4, 8, 30, tzinfo=ET)
    ticks = iter([limit - timedelta(minutes=1)])           # 08:29 at the app read, then 08:30

    def now():
        return next(ticks, limit)
    calls = []
    with pytest.raises(R.Deferred):
        R.refresh(d3, None, app_client=_app(_bars(d3), {d3: 7405.98}),
                  rebuild=lambda out: calls.append("rebuild"), fetch=lambda: calls.append("fetch"),
                  not_after=limit, now_fn=now)
    assert calls == [] and not data.SPOT_STORE.exists()
    assert "2026-12-03" not in json.loads(data.SETTLE_STORE.read_text())


# --- the measured fee (ADR-0012): the served files never stay at the old fee -----------
def test_a_summary_published_at_an_older_fee_is_republished_without_a_new_day(root, monkeypatch):
    _calendar(monkeypatch, [])                                  # nothing new to add
    (data.OUT / "summary.json").write_text(json.dumps(
        {"period": {"last": "2026-12-02"}, "headline": {"fee_per_contract": 0.55}}))

    def boom(req):
        raise AssertionError("republishing needs no app read")
    client = httpx.Client(base_url="http://app", transport=httpx.MockTransport(boom))
    calls = []
    assert R.refresh(date(2026, 12, 2), None, app_client=client,
                     rebuild=lambda out: calls.append("rebuild"),
                     fetch=lambda: calls.append("fetch")) is True
    assert calls == ["fetch", "rebuild"]
    # At the current fee it's quiet.
    from scripts.xsp_full_bt_report import HEAD_FEE
    (data.OUT / "summary.json").write_text(json.dumps(
        {"period": {"last": "2026-12-02"}, "headline": {"fee_per_contract": HEAD_FEE}}))
    calls.clear()
    assert R.refresh(date(2026, 12, 2), None, app_client=client,
                     rebuild=lambda out: calls.append("rebuild"), fetch=lambda: None) is True
    assert calls == []


def test_the_report_refuses_runs_from_an_older_fee(tmp_path, monkeypatch):
    from scripts import xsp_full_bt_report as rep
    out = tmp_path / "xsp_full_bt"
    for v in ("carry15_1m", "carry15", "strict_1m", "carry15_1m_confirm", "carry15_confirm"):
        (out / v).mkdir(parents=True)
        (out / v / "results.json").write_text(json.dumps({"by_width": {"w0.05_fee0.55": {}}}))
    monkeypatch.setattr(rep, "OUT", out)
    monkeypatch.setattr("sys.argv", ["xsp_full_bt_report", "--dest", str(out),
                                     "--md", str(out / "report.md")])
    with pytest.raises(SystemExit, match="predate"):
        rep.main()
    assert not (out / "summary.json").exists()                 # served files untouched
