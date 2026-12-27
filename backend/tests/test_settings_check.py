"""A bad line in the settings never stops the app: the setting is named (never its value) and
takes its default, its own strategy opens nothing new, and closes, stops, settlement and Kill
go on (app/settings_check.py). Every file and value here is made up."""
from __future__ import annotations

import json
import logging
import math

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app import settings_check as sc
from app.broker import account_mode as am
from app.config import Settings, get_settings
from app.strategies.iron_fly.params import IronFlyParams
from app.strategies.qqq_credit_spread.params import QqqSpreadParams
from tests._subprocess import run_python
from tests.test_order_arming import alerts, live_service, quiet_startup  # noqa: F401

QQQ, XSP = sc.QQQ, sc.XSP
FIELDS = Settings.model_fields
TYPED = [n for n, f in FIELDS.items() if f.annotation is not str and n != "enable_live_orders"]
FLOATS = [n for n in TYPED if FIELDS[n].annotation is float]
CHECKED = [*TYPED, "xsp_fly_entry_time", "xsp_fly_mode"]
SECRET = "zz-made-up-value"


def load(tmp_path, content) -> Settings:
    path = tmp_path / "settings.env"
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return Settings(_env_file=str(path))


def use(monkeypatch, tmp_path, content) -> Settings:
    """The running app's settings, as if it had started with this file."""
    new, s = load(tmp_path, content), get_settings()
    plain = load(tmp_path, "")
    for n in FIELDS:                       # only what the file changes: a test's own keys stay
        if n in new.bad_settings() or getattr(new, n) != getattr(plain, n):
            monkeypatch.setattr(s, n, getattr(new, n))
    monkeypatch.setattr(s, "_bad", set(new.bad_settings()))
    monkeypatch.setattr(s, "_bad_lines", new.bad_lines())
    monkeypatch.setattr(s, "_unreadable", new.unreadable())
    return s


def expected(name):
    return sc.ASSUMED[name][0] if name in sc.ASSUMED else FIELDS[name].default


# --- every setting, every kind of bad line ------------------------------------------------------
@pytest.mark.parametrize("how, raw", [("file", ""), ("file", SECRET), ("environment", ""),
                                      ("environment", SECRET), ("environment", "'")])
def test_an_empty_or_invalid_value_never_stops_the_start(tmp_path, monkeypatch, raw, how):
    for name in CHECKED:
        with monkeypatch.context() as m:
            if how == "environment":
                m.setenv(name.upper(), raw)
            s = load(tmp_path, f"{name.upper()}={raw}\nTT_ACCOUNT_NUMBER=kept\n"
                     if how == "file" else "TT_ACCOUNT_NUMBER=kept\n")
        assert s.bad_settings() == [name], name
        assert getattr(s, name) == expected(name), name
        assert s.tt_account_number == "kept"                       # the other lines still count


@pytest.mark.parametrize("form", ["{0}=", "{0}: x"])
def test_the_values_that_protect_a_position_are_these(tmp_path, form):
    """Written out: a bad line never turns a protection off, nor a cap into "no cap"."""
    s = load(tmp_path, "".join(form.format(n.upper()) + "\n" for n in CHECKED))
    assert s.xsp_fly_flatten_on_daily_loss is True              # its default is off
    assert s.qqq_spread_hold_to_expiry is True
    assert (s.qqq_spread_max_spreads, s.xsp_fly_max_flies) == (0, 0)
    p = IronFlyParams.for_xsp(s)
    assert (p.broker_stops, p.flatten_on_daily_loss, p.mode) == (True, True, "alpaca_paper")
    assert (p.stop_mult, p.broker_stop_offset, p.max_daily_loss_per_contract) == (1.5, 0.10, 1000.0)
    assert p.fees_per_contract == 0.61                          # not the dataclass's 1.00


@pytest.mark.parametrize("line", ["{0}: 5", "{0} 5", "{0}", "{0}:5", "{0}='5", 'export {0} "5'])
def test_a_line_the_reader_skips_is_noticed(tmp_path, line):
    for name in CHECKED:
        other = "scan_interval_seconds" if name == "max_strategies" else "max_strategies"
        s = load(tmp_path, f"A=1\n{line.format(name.upper())}\n{other.upper()}=7\n")
        assert s.bad_settings() == [name] and s.bad_lines() == [], (name, line)
        assert getattr(s, name) == expected(name) and getattr(s, other) == 7


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "NaN"])
def test_a_number_that_is_not_finite_is_bad(tmp_path, raw):
    for name in FLOATS:
        s = load(tmp_path, f"{name.upper()}={raw}\n")
        assert s.bad_settings() == [name] and math.isfinite(getattr(s, name)), name


def test_a_number_out_of_range_is_bad_and_its_limits_are_not(tmp_path):
    for name, (low, high, open_low) in sc._RANGE.items():
        step = 1 if FIELDS[name].annotation is not float else 0.001
        bad = [low - step] + ([low] if open_low else []) + [high + step]
        good = ([] if open_low else [low]) + [high]
        for v in bad:
            assert load(tmp_path, f"{name.upper()}={v}\n").bad_settings() == [name], (name, v)
        for v in good:
            assert load(tmp_path, f"{name.upper()}={v}\n").bad_settings() == [], (name, v)


@pytest.mark.parametrize("line, bad", [
    # A wait of 0 never enters: the wake-up always comes a few ms late.
    ("XSP_FLY_ENTRY_GRACE_SECONDS=0", True), ("XSP_FLY_ENTRY_GRACE_SECONDS=5", False),
    # QQQ's grace must outlast a re-price, or the fund read eats the entry window.
    ("QQQ_SPREAD_GRACE_MINUTES=1", True), ("QQQ_SPREAD_GRACE_MINUTES=2", False),
    ("QQQ_SPREAD_GRACE_MINUTES=271", True),
    ("QQQ_SPREAD_REPRICE_SECONDS=0", True), ("QQQ_SPREAD_REPRICE_SECONDS=60", False),
    ("QQQ_SPREAD_REPRICE_SECONDS=61", True),
    # A credit that rounds to nothing would offer the full risk for free.
    ("QQQ_SPREAD_MIN_CREDIT=0", True), ("QQQ_SPREAD_MIN_CREDIT=0.004", True),
    ("QQQ_SPREAD_MIN_CREDIT=0.01", False), ("QQQ_SPREAD_MIN_CREDIT=1.01", True),
    ("QQQ_SPREAD_PIN_BAND=-0.1", True), ("QQQ_SPREAD_MAX_SPREADS=-1", True),
    ("QQQ_SPREAD_MAX_SPREADS=0", False), ("XSP_FLY_FEES_PER_CONTRACT=-1", True),
    ("XSP_FLY_MAX_QUOTE_AGE=0", True), ("XSP_FLY_MAX_LEG_SPREAD=0", True),
    # A larger offset leaves the stop order no valid price; more minutes skip every half day.
    ("XSP_FLY_BROKER_STOP_OFFSET=1", False), ("XSP_FLY_BROKER_STOP_OFFSET=1.01", True),
    ("XSP_FLY_MIN_MINUTES_TO_CLOSE=180", False), ("XSP_FLY_MIN_MINUTES_TO_CLOSE=181", True),
    ("XSP_FLY_BROKER_STOP_OFFSET=-0.1", True), ("XSP_FLY_MAX_DAILY_LOSS_PER_CONTRACT=0", True)])
def test_the_limits_that_matter_most_written_out(tmp_path, line, bad):
    assert bool(load(tmp_path, line + "\n").bad_settings()) is bad


def test_every_strategy_number_has_a_range():
    numbers = {n for n in TYPED if n.startswith(("qqq_spread_", "xsp_fly_"))
               and FIELDS[n].annotation is not bool}
    assert numbers == set(sc._RANGE) - {"max_strategies"}


def test_the_defaults_are_never_bad(tmp_path):
    lines = "".join(f"{n.upper()}={f.default}\n" for n, f in FIELDS.items()
                    if n in CHECKED and f.default is not None)
    s = load(tmp_path, lines)
    assert s.bad_settings() == [] and s.bad_lines() == [] and s.unreadable() is None
    assert load(tmp_path, "").bad_settings() == []
    assert QqqSpreadParams._from(s).validate() == [] and IronFlyParams._xsp(s).validate() == []


def test_a_line_tied_to_no_setting_is_reported_by_number(tmp_path):
    s = load(tmp_path, f"# a comment\n\nMAX_STRATEGIES=7\n{SECRET} {SECRET}\n: 5\nUNKNOWN=1\n")
    assert s.bad_lines() == [4, 5] and s.bad_settings() == [] and s.max_strategies == 7


VALID = {
    "a byte order mark before a comment": "\ufeff# my settings\nQQQ_SPREAD_PIN_BAND=0.2\n",
    "a byte order mark before a blank line": "\ufeff\n\nQQQ_SPREAD_PIN_BAND=0.2\n",
    "an invisible character before a comment": "\u200b# x\nQQQ_SPREAD_PIN_BAND=0.2\n",
    "the name in a note above": "NOTES='before:\nQQQ_SPREAD_PIN_BAND=0.3'\nQQQ_SPREAD_PIN_BAND=0.2\n",
    "the name in a note below": "QQQ_SPREAD_PIN_BAND=0.2\nNOTES='before:\nQQQ_SPREAD_PIN_BAND=0.3'\n",
    "a bad line above a good one": "QQQ_SPREAD_PIN_BAND: 0.3\nQQQ_SPREAD_PIN_BAND=0.2\n",
    "a junk value above a good one": "QQQ_SPREAD_PIN_BAND=junk\nQQQ_SPREAD_PIN_BAND=0.2\n",
    "a longer name": "QQQ_SPREAD_PIN_BAND=0.2\nQQQ_SPREAD_PIN_BAND-OLD=0.3\nQQQ_SPREAD_PIN_BAND.bak=1\n"
                     "MY_QQQ_SPREAD_PIN_BAND=4\nQQQ_SPREAD_PIN_BAND_OLD=5\n",
    "a commented copy": "#QQQ_SPREAD_PIN_BAND: 5\n  # QQQ_SPREAD_PIN_BAND 5\nQQQ_SPREAD_PIN_BAND=0.2\n",
    "an odd key with the name as its value": "1=QQQ_SPREAD_PIN_BAND\nQQQ_SPREAD_PIN_BAND=0.2\n",
    "Windows line ends": "# x\r\n\r\nQQQ_SPREAD_PIN_BAND=0.2\r\nexport TT_ACCOUNT_NUMBER='1'\r\n",
    "quotes and comments": "export QQQ_SPREAD_PIN_BAND = '0.2'   # note\n",
}


@pytest.mark.parametrize("content", VALID.values(), ids=VALID)
def test_a_file_that_works_is_never_flagged_and_its_value_stays(tmp_path, content):
    """A false alarm would cost a trading day."""
    s = load(tmp_path, content)
    assert s.qqq_spread_pin_band == 0.2
    assert s.bad_settings() == [] and s.bad_lines() == [] and s.unreadable() is None


def test_an_exit_setting_keeps_the_good_line_below_a_bad_one(tmp_path):
    s = load(tmp_path, "QQQ_SPREAD_HOLD_TO_EXPIRY: true\nQQQ_SPREAD_HOLD_TO_EXPIRY=false\n")
    assert s.qqq_spread_hold_to_expiry is False and s.bad_settings() == []


def test_a_bad_line_below_a_good_one_counts_as_the_last_word(tmp_path):
    for bad in ("QQQ_SPREAD_PIN_BAND: 0.3", "QQQ_SPREAD_PIN_BAND=junk"):
        s = load(tmp_path, f"QQQ_SPREAD_PIN_BAND=0.2\n{bad}\n")
        assert s.bad_settings() == ["qqq_spread_pin_band"] and s.qqq_spread_pin_band == 0.15


@pytest.mark.parametrize("prefix", ["\u200b", "-", "- ", "$", ";", "\ufeff", "\n\ufeff", "* ", "é"])
def test_a_stray_character_before_a_name_is_noticed(tmp_path, prefix):
    s = load(tmp_path, f"{prefix}QQQ_SPREAD_MAX_SPREADS=0\nMAX_STRATEGIES=7\n")
    assert s.bad_settings() == ["qqq_spread_max_spreads"], repr(prefix)
    assert s.qqq_spread_max_spreads == 0 and s.max_strategies == 7     # a cap of 0 is never "not set"


def test_a_file_in_another_encoding_is_noticed(tmp_path):
    text = "QQQ_SPREAD_PIN_BAND=0.2\nMAX_STRATEGIES=7\n"
    assert load(tmp_path, text.encode("utf-16-be")).bad_lines()          # no mark: reads as text
    assert load(tmp_path, text.encode("utf-16-le")).bad_lines()
    assert load(tmp_path, text.encode("utf-16")).unreadable()


def test_settings_lost_between_old_mac_line_ends_are_named(tmp_path):
    s = load(tmp_path, "TT_ACCOUNT_NUMBER='1\rQQQ_SPREAD_PIN_BAND=0.2\rX=1'\rMAX_STRATEGIES=7\r")
    assert s.bad_settings() == ["qqq_spread_pin_band"] and s.max_strategies == 7


def test_a_dashboard_save_repairs_the_login_line(tmp_path, monkeypatch):
    """A saved token is appended below a line that can't be read."""
    from app import settings_file
    path = tmp_path / "settings.env"
    path.write_text("TT_REFRESH_TOKEN: old\n")
    monkeypatch.setenv("APP_ENV_FILE", str(path))
    monkeypatch.setenv("TS_LIVE_SERVICE", "1")
    monkeypatch.delenv("TT_REFRESH_TOKEN")
    assert Settings(_env_file=str(path)).bad_settings() == ["tt_refresh_token"]
    settings_file.write_env({"TT_REFRESH_TOKEN": "new"})
    s = Settings(_env_file=str(path))
    assert s.bad_settings() == [] and s.tt_refresh_token == "new"


# --- values that break the check itself ------------------------------------------------------------
def test_every_range_ends_somewhere():
    assert all(math.isfinite(high) for _, high, _ in sc._RANGE.values())


@pytest.mark.parametrize("raw", ["3000000000", "1e300", "9" * 400, "-3000000000"])
def test_a_huge_number_never_stops_the_start(tmp_path, monkeypatch, raw):
    from app.strategies import registry
    numbers = [n for n in sc._RANGE]
    for name in numbers:
        with monkeypatch.context() as m:
            use(m, tmp_path, f"{name.upper()}={raw}\n")
            assert get_settings().bad_settings() == [name], name
            assert all(registry.get_strategy(k).resume_block_reason() is None for k in (QQQ, XSP))
            am.entries_block_reason(QQQ), am.entries_block_reason(XSP), am.entries_blocked_text()


def test_a_check_that_raises_counts_as_not_fitting(monkeypatch):
    """Set past the limits, straight on the running settings: the check overflows."""
    monkeypatch.setattr(get_settings(), "xsp_fly_entry_fill_cutoff_before_close", 3e9)
    assert IronFlyParams.for_xsp().entry_fill_cutoff_before_close == 30.0
    assert "XSP_FLY_ENTRY_TIME" in am.entries_block_reason(XSP)
    assert am.entries_block_reason(QQQ) is None


@pytest.mark.parametrize("raw", ["~nosuchuser-here/x", ""])
def test_a_folder_that_cannot_be_resolved_takes_the_default(tmp_path, monkeypatch, raw):
    use(monkeypatch, tmp_path, f"QQQ_SPREAD_LIVE_DIR={raw}\n")
    s = get_settings()
    assert s.bad_settings() == ["qqq_spread_live_dir"]
    assert s.qqq_spread_live_dir == FIELDS["qqq_spread_live_dir"].default
    assert am.entries_block_reason(QQQ) is None
    from app.strategies.qqq_credit_spread import QqqCreditSpreadStrategy
    QqqCreditSpreadStrategy()


@pytest.mark.parametrize("raw, bad", [("zz", True), ("2026-13-01", True), ("2026-12-01", False),
                                      ("", False)])
def test_a_bad_true_up_date_is_named_and_blocks_nothing(tmp_path, monkeypatch, raw, bad):
    use(monkeypatch, tmp_path, f"XSP_FLY_SETTLEMENT_TRUEUP_SINCE={raw}\n")
    assert bool(get_settings().bad_settings()) is bad
    assert am.entries_block_reason(XSP) is None
    assert get_settings().xsp_fly_settlement_trueup_since == ("" if bad else raw)


def test_a_huge_number_of_strategies_never_reaches_the_registry(tmp_path):
    s = load(tmp_path, "MAX_STRATEGIES=100000000\n")
    assert s.max_strategies == 5 and s.bad_settings() == ["max_strategies"]
    assert load(tmp_path, "MAX_STRATEGIES=100\n").bad_settings() == []


def test_a_very_long_line_is_read_quickly(tmp_path):
    from time import perf_counter
    t = perf_counter()
    assert load(tmp_path, "-" * 200_000 + "\n").bad_lines() == [1]
    assert perf_counter() - t < 5                           # it took minutes before


def test_a_named_pipe_or_a_list_of_files_does_not_hang_or_raise(tmp_path):
    import os
    os.mkfifo(tmp_path / "pipe")
    assert sc.read_file(tmp_path / "pipe", set(FIELDS)) == sc.FileCheck()
    assert sc.read_file((tmp_path / "a", tmp_path / "b"), set(FIELDS)) == sc.FileCheck()


def test_a_line_of_a_removed_setting_is_ignored_however_it_looks(tmp_path):
    s = load(tmp_path, "EMA_FAST: 9\nXOVER_SLOW\nVIX_WAIT_POLL_SECONDS 5\nEMA_SLOW=\n")
    assert s.bad_lines() == [] and s.bad_settings() == []


def test_settings_swallowed_by_a_quote_are_named(tmp_path):
    s = load(tmp_path, 'TT_ACCOUNT_NUMBER="1\nQQQ_SPREAD_PIN_BAND=0.2\nMAX_STRATEGIES=7"\n')
    assert s.bad_settings() == ["max_strategies", "qqq_spread_pin_band"]


def test_the_process_environment_wins_over_an_unreadable_line(tmp_path, monkeypatch):
    monkeypatch.setenv("QQQ_SPREAD_PIN_BAND", "0.3")
    s = load(tmp_path, "QQQ_SPREAD_PIN_BAND: 5\n")
    assert s.bad_settings() == [] and s.qqq_spread_pin_band == 0.3


@pytest.mark.parametrize("line", ["ENABLE_LIVE_ORDERS: false", "ENABLE_LIVE_ORDERS false",
                                  "ENABLE_LIVE_ORDERS"])
def test_an_unreadable_leftover_order_switch_blocks_too(tmp_path, line):
    s = load(tmp_path, line + "\n")
    assert s.enable_live_orders is False and s.bad_settings() == []


# --- what it blocks -------------------------------------------------------------------------------
def test_each_group_blocks_what_the_plan_says():
    blocks = {n: sc.owners(n) for n in FIELDS}
    assert {n for n in TYPED if blocks[n] == ()} == {
        "sanity_rel_spread", "sanity_abs_spread", "sanity_max_jump_pct",
        "sanity_jump_window_seconds", "history_cache_enabled", "history_cache_ttl_hours",
        "max_strategies", "scan_interval_seconds", "asyncio_slow_callback_ms",
        "trade_stream_shadow", "xover_risk_per_trade_pct", "xover_max_positions",
        "xover_max_portfolio_risk_pct", "xover_max_daily_loss_pct", "xover_max_trades_per_day",
        "xsp_fly_stop_mult", "xsp_fly_close_before_settlement"}
    assert all(blocks[n] == (QQQ,) for n in TYPED if n.startswith("qqq_spread_"))
    unused = {"xsp_fly_stop_mult", "xsp_fly_close_before_settlement"}
    assert all(blocks[n] == (XSP,) for n in CHECKED if n.startswith("xsp_fly_") and n not in unused)
    for n in ("apca_api_key_id", "apca_api_secret_key", "apca_api_base_url", "database_url",
              "tt_provider_secret", "tt_refresh_token"):
        assert blocks[n] == (QQQ, XSP), n


@pytest.mark.parametrize("line, blocked", [
    ("QQQ_SPREAD_MIN_CREDIT=nan", {QQQ}), ("XSP_FLY_WING_WIDTH=", {XSP}),
    ("XSP_FLY_MODE=live", {XSP}), ("XSP_FLY_ENTRY_TIME=noon", {XSP}),
    ("MAX_STRATEGIES=", set()), ("APP_NAME=", set()), ("SANITY_REL_SPREAD=x", set()),
    ("APCA_API_BASE_URL: x", {QQQ, XSP}), ("what is this", {QQQ, XSP}),
    ("QQQ_SPREAD_CLOSE_DEADLINE_SECONDS=900", {QQQ}),       # in range, but after the sweep
    ("XSP_FLY_ENTRY_TIME=12:45", {XSP})])                   # after a half day's cutoff
def test_only_its_own_strategy_is_blocked(tmp_path, monkeypatch, line, blocked):
    use(monkeypatch, tmp_path, line + "\n")
    assert {k for k in (QQQ, XSP) if am.entries_block_reason(k)} == blocked
    assert am.entries_block_reason() is None                          # nothing global
    text = am.entries_blocked_text()
    assert bool(text) == bool(blocked)
    assert len(am.bad_settings_text()) == 1


def test_the_settings_that_block_nothing_really_change_nothing(tmp_path):
    """XSP's stop multiple, trigger and hold to settlement are fixed in code."""
    a = IronFlyParams.for_xsp(load(tmp_path, ""))
    b = IronFlyParams.for_xsp(load(tmp_path, "XSP_FLY_STOP_MULT=3\nXSP_FLY_STOP_TRIGGER=mark\n"
                                             "XSP_FLY_CLOSE_BEFORE_SETTLEMENT=true\n"))
    assert a == b


def test_a_failed_morning_check_still_blocks_both(tmp_path, monkeypatch):
    use(monkeypatch, tmp_path, "QQQ_SPREAD_MIN_CREDIT=nan\n")
    am._set_entries_block("the morning live account check failed: x")
    try:
        assert am.entries_block_reason(XSP) == am.entries_block_reason(QQQ) \
            == am.entries_blocked_text() == "the morning live account check failed: x"
    finally:
        am._set_entries_block(None)


@pytest.mark.parametrize("live, saved, blocked", [
    (False, None, True), (True, None, True), (True, {}, True), (True, {QQQ: 1}, False)])
def test_a_bad_cap_blocks_only_when_its_line_is_used(tmp_path, monkeypatch, live, saved, blocked):
    use(monkeypatch, tmp_path, "QQQ_SPREAD_MAX_SPREADS=\n")
    monkeypatch.setattr(am, "is_live", lambda: live)
    monkeypatch.setattr(am, "_db_caps", saved)
    assert bool(am.entries_block_reason(QQQ)) is blocked
    assert am.strategy_cap(QQQ) == (0 if blocked else 1)              # never "no cap"


def test_only_the_numbers_that_do_not_fit_give_way(tmp_path, monkeypatch):
    """The others may protect an open position, so a clash elsewhere never resets them."""
    use(monkeypatch, tmp_path, "QQQ_SPREAD_CLOSE_DEADLINE_SECONDS=900\nQQQ_SPREAD_PIN_BAND=0.4\n"
        "QQQ_SPREAD_REPRICE_SECONDS=7\nQQQ_SPREAD_HOLD_TO_EXPIRY=false\n")
    p = QqqSpreadParams.from_settings()
    assert p.validate() == [] and (p.final_close_seconds, p.close_deadline_seconds) == (600, 300)
    assert (p.pin_band, p.reprice_seconds, p.hold_to_expiry) == (0.4, 7.0, False)
    use(monkeypatch, tmp_path, "XSP_FLY_ENTRY_FILL_CUTOFF_BEFORE_CLOSE=200\n"
        "XSP_FLY_MAX_DAILY_LOSS_PER_CONTRACT=150\nXSP_FLY_BROKER_STOP_OFFSET=0.25\n"
        "XSP_FLY_BROKER_STOPS=false\n")
    p = IronFlyParams.for_xsp()
    assert p.validate() == [] and p.entry_fill_cutoff_before_close == 30.0
    assert (p.max_daily_loss_per_contract, p.broker_stop_offset, p.broker_stops) \
        == (150.0, 0.25, False)


def test_no_other_numbers_in_range_can_clash(tmp_path):
    """Each number at both ends of its range, the pair at its defaults: always valid."""
    from itertools import product
    for key, build in ((QQQ, QqqSpreadParams._from), (XSP, IronFlyParams._xsp)):
        names = [n for n in sc._RANGE if key in sc.owners(n) and n not in sc.PAIRS[key]
                 and n not in sc.CAPS]
        ends = []
        for n in names:
            low, high, open_low = sc._RANGE[n]
            step = 1 if FIELDS[n].annotation is int else 0.001
            ends.append((low + step if open_low else low, high))
        for which in (0, 1):
            s = load(tmp_path, "".join(f"{n.upper()}={e[which]}\n" for n, e in zip(names, ends)))
            assert s.bad_settings() == [] and build(s).validate() == [], (key, which)
        for (i, a), (j, b) in product(enumerate(names), repeat=2):       # one low, one high
            if i != j:
                s = load(tmp_path, f"{a.upper()}={ends[i][0]}\n{b.upper()}={ends[j][1]}\n")
                assert build(s).validate() == [], (a, b)


# --- names, never values --------------------------------------------------------------------------
@pytest.mark.usefixtures("armed")
def test_the_status_names_the_settings_and_never_a_value(tmp_path, monkeypatch, caplog):
    with caplog.at_level(logging.DEBUG):
        use(monkeypatch, tmp_path, f"QQQ_SPREAD_MIN_CREDIT={SECRET}\nMAX_STRATEGIES={SECRET}\n"
            f"{SECRET} {SECRET}\nXSP_FLY_WING_WIDTH: {SECRET}\n")
        out = TestClient(main.app).get("/api/system/status").json()
    row = {"setting": None, "line": None, "used": None, "text": None}
    assert out["settings_problems"] == [
        {**row, "setting": "MAX_STRATEGIES", "used": "default used", "blocks": []},
        {**row, "setting": "QQQ_SPREAD_MIN_CREDIT", "used": "default used", "blocks": ["QQQ"]},
        {**row, "setting": "XSP_FLY_WING_WIDTH", "used": "default used", "blocks": ["XSP"]},
        {**row, "line": 3, "blocks": ["QQQ", "XSP"]}]
    assert out["entries_blocked_by_settings"] == ["QQQ", "XSP"]
    assert "QQQ_SPREAD_MIN_CREDIT" in out["entries_blocked"]
    assert "XSP_FLY_WING_WIDTH" in out["entries_blocked"]
    assert SECRET not in json.dumps(out) + caplog.text


def test_the_dashboard_can_tell_what_each_problem_does(tmp_path, monkeypatch):
    monkeypatch.delenv("TT_REFRESH_TOKEN")           # the test run's own blank one would win
    use(monkeypatch, tmp_path, "XSP_FLY_FLATTEN_ON_DAILY_LOSS=\nTT_REFRESH_TOKEN: x\n"
        "QQQ_SPREAD_MAX_SPREADS=\nQQQ_SPREAD_CLOSE_DEADLINE_SECONDS=900\n")
    monkeypatch.setattr(am, "is_live", lambda: True)
    monkeypatch.setattr(am, "_db_caps", {QQQ: 1})
    got = {p["setting"] or p["text"]: (p["used"], p["blocks"]) for p in am.settings_problems()}
    assert got == {
        "QQQ_SPREAD_MAX_SPREADS": ("treated as 0", []),         # the saved cap is used
        "TT_REFRESH_TOKEN": ("line ignored", ["QQQ", "XSP"]),
        "XSP_FLY_FLATTEN_ON_DAILY_LOSS": ("treated as on", ["XSP"]),
        "QQQ_SPREAD_FINAL_CLOSE_SECONDS and QQQ_SPREAD_CLOSE_DEADLINE_SECONDS don't fit together":
            ("defaults used", ["QQQ"])}


def test_a_failed_morning_check_is_never_called_a_settings_block(tmp_path, monkeypatch):
    use(monkeypatch, tmp_path, "QQQ_SPREAD_MIN_CREDIT=nan\n")
    assert am.entries_blocked_by_settings() == ["QQQ"]
    am._set_entries_block("the morning live account check failed: x")
    try:
        assert am.entries_blocked_by_settings() == []
    finally:
        am._set_entries_block(None)


def test_with_no_bad_line_the_status_has_nothing_new():
    out = TestClient(main.app).get("/api/system/status").json()
    assert "entries_blocked_by_settings" not in out
    assert "settings_problems" not in out and "entries_blocked" not in out


@pytest.mark.parametrize("content, said", [
    ("", None),
    (f"QQQ_SPREAD_HOLD_TO_EXPIRY={SECRET}\nXSP_FLY_FLATTEN_ON_DAILY_LOSS=\n",
     "No new QQQ or XSP entries"),
    ("MAX_STRATEGIES=\n", "They block no trading")])
def test_one_alert_at_startup(live_service, quiet_startup, alerts, tmp_path, monkeypatch,  # noqa: F811
                              content, said):
    use(monkeypatch, tmp_path, content)
    with TestClient(main.app) as client:
        assert client.get("/health").json()["trader"] is True             # it trades: closes, Kill
    got = [m for k, m in alerts if k == "account_mode_check"]
    assert len(got) == (said is not None)
    if said:
        assert said in got[0] and SECRET not in got[0]
    if "QQQ" in content:
        assert "treated as hold to expiry" in got[0] and "treated as on" in got[0]
        assert "Kill, closes and stops still work" in got[0]


# --- a file that can't be read, and the identity settings -----------------------------------------
@pytest.mark.parametrize("make", ["not utf-8", "no permission"])
def test_an_unreadable_file_starts_as_an_observer(live_service, quiet_startup, alerts,  # noqa: F811
                                                  tmp_path, monkeypatch, make):
    if make == "not utf-8":
        use(monkeypatch, tmp_path, b"MAX_STRATEGIES=7\nX=\xff\xfe\n")
    else:
        path = tmp_path / "settings.env"
        path.write_text("MAX_STRATEGIES=7\n")
        path.chmod(0)
        s = Settings(_env_file=str(path))
        monkeypatch.setattr(get_settings(), "_unreadable", s.unreadable())
    monkeypatch.setattr(main, "settings", get_settings())   # another test may have cleared the cache
    assert get_settings().unreadable()
    with TestClient(main.app) as client:
        assert client.get("/health").json()["trader"] is False
        why = client.get("/api/system/status").json()["trader_reason"]
        assert "the settings file" in why
        assert client.post("/api/dashboard/kill-switch").status_code == 503
    ((kind, message),) = alerts
    assert "the settings file" in message and "Kill doesn't work" in message


CHILD = """
import asyncio, app.main as main
async def go():
    async with main.lifespan(main.app):
        from app.broker import account_mode as am
        print("STARTED", am.bad_settings_text())
asyncio.run(go())
"""


@pytest.mark.parametrize("extra, starts", [
    ({"QQQ_SPREAD_PIN_BAND": "", "XSP_FLY_ENTRY_TIME": "x", "XSP_FLY_MODE": "live",
      "APP_NAME": "", "SCAN_INTERVAL_SECONDS": "x"}, True),
    ({"QQQ_SPREAD_LIVE_DIR": "~nosuchuser-here/x",
      "XSP_FLY_ENTRY_FILL_CUTOFF_BEFORE_CLOSE": "3000000000"}, True),
    ({"DATABASE_URL": ""}, False), ({"DATABASE_URL": "not a database"}, False)])
def test_the_whole_app_starts_or_refuses(tmp_path, extra, starts):
    """In a process of its own, imports included. A bad database address still refuses."""
    out = run_python(CHILD, **{"DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path}/child.db", **extra})
    assert (out.returncode == 0) is starts, out.stdout + out.stderr
    assert ("STARTED" in out.stdout) is starts
    if starts:
        assert all(n in out.stdout for n in extra)


@pytest.mark.usefixtures("armed")
@pytest.mark.parametrize("url", ["", "x", "https://api.alpaca.markets.example"])
def test_a_bad_broker_address_still_refuses_every_order(monkeypatch, url):
    from app.broker import alpaca_client as ac
    s = get_settings()
    monkeypatch.setattr(s, "apca_api_key_id", "PK")
    monkeypatch.setattr(s, "apca_api_secret_key", "sk")
    monkeypatch.setattr(s, "apca_api_base_url", url)
    with pytest.raises(ac.PaperLockError):
        ac.trading_base()


# --- the workers come back ------------------------------------------------------------------------
ALL_BAD = "".join(f"{n.upper()}=\n" for n in CHECKED)
FILES = {
    "every setting empty": ALL_BAD,
    "every number not finite": "".join(f"{n.upper()}=nan\n" for n in FLOATS),
    "every line unreadable": "".join(f"{n.upper()}: 1\n" for n in CHECKED),
    "numbers that don't fit": "QQQ_SPREAD_CLOSE_DEADLINE_SECONDS=900\nXSP_FLY_ENTRY_TIME=12:45\n",
    "mode live": "XSP_FLY_MODE=live\nQQQ_SPREAD_REPRICE_SECONDS=0\n",
    "a stray line": "what is this\n",
}


@pytest.mark.parametrize("content", FILES.values(), ids=FILES)
def test_no_file_keeps_a_worker_from_resuming(tmp_path, monkeypatch, content):
    from app.strategies import registry
    from app.strategies.iron_fly.alpaca_executor import AlpacaFlyExecutor
    use(monkeypatch, tmp_path, content)
    for key in (QQQ, XSP):
        strat = registry.get_strategy(key)
        assert strat.resume_block_reason() is None and strat.params.validate() == []
        assert am.entries_block_reason(key)
    assert isinstance(registry.get_strategy(XSP).build_runner().ex, AlpacaFlyExecutor)


def test_one_bad_setting_at_a_time_never_keeps_a_worker_from_resuming(tmp_path, monkeypatch):
    from app.strategies import registry
    for name in CHECKED:
        with monkeypatch.context() as m:
            use(m, tmp_path, f"{name.upper()}=\n")
            assert all(registry.get_strategy(k).resume_block_reason() is None for k in (QQQ, XSP))


# --- the check before a restart -------------------------------------------------------------------
@pytest.mark.parametrize("content, code, said", [
    (b"MAX_STRATEGIES=7\n", 0, ["OK", "settings.env", "Settings lines read: 1"]),
    (f"QQQ_SPREAD_PIN_BAND={SECRET}\n{SECRET} {SECRET}\n".encode(), 1,
     ["QQQ_SPREAD_PIN_BAND", "line 2", "No new QQQ entries", "No new XSP entries"]),
    (b"MAX_STRATEGIES=\n", 1, ["MAX_STRATEGIES", "block no trading"]),
    (b"ENABLE_LIVE_ORDERS=\n", 1, ["delete the whole line", "No new QQQ or XSP entries"]),
    (b"A=\xff\n", 1, ["Kill doesn't work"])])
def test_the_script_names_what_is_wrong(tmp_path, content, code, said):
    path = tmp_path / "settings.env"
    path.write_bytes(content)
    out = run_python("import runpy, sys\nsys.argv = ['check_settings']\n"
                     "runpy.run_module('scripts.check_settings', run_name='__main__')\n",
                     APP_ENV_FILE=str(path))
    assert out.returncode == code, out.stdout + out.stderr
    assert all(x in out.stdout for x in said), out.stdout
    assert SECRET not in out.stdout + out.stderr
    assert path.read_bytes() == content


@pytest.mark.parametrize("where", ["app.settings_check.read_file", "app.config.get_settings",
                                   "app.broker.account_mode.bad_settings_text"])
@pytest.mark.parametrize("error", ["ValueError", "SystemExit", "BaseException"])
def test_the_script_never_prints_an_errors_text(tmp_path, where, error):
    path = tmp_path / "settings.env"
    path.write_text(f"TT_REFRESH_TOKEN={SECRET}\n")
    module, name = where.rsplit(".", 1)
    out = run_python(f"import importlib, runpy, sys\nsys.argv = ['check_settings']\n"
                     f"m = importlib.import_module({module!r})\n"
                     f"def broken(*a, **k):\n    raise {error}(open({str(path)!r}).read())\n"
                     f"m.{name} = broken\n"
                     f"runpy.run_module('scripts.check_settings', run_name='__main__')\n",
                     APP_ENV_FILE=str(path))
    assert out.returncode == 2 and f"THE CHECK FAILED ({error})" in out.stdout, out.stdout + out.stderr
    assert SECRET not in out.stdout + out.stderr and "Traceback" not in out.stderr


def test_no_line_of_any_kind_reaches_the_scripts_output(tmp_path):
    """A made-up secret in every setting, in every bad form, and in lines tied to nothing."""
    path = tmp_path / "settings.env"
    lines = [form.format(n.upper(), SECRET) for n in FIELDS
             for form in ("{0}={1}", "{0}: {1}", "{0} {1}", "{0}='{1}")]
    path.write_text("\n".join([*lines, SECRET, f"{SECRET} {SECRET}", f"={SECRET}", f"'{SECRET}"]))
    out = run_python("import runpy, sys\nsys.argv = ['check_settings']\n"
                     "runpy.run_module('scripts.check_settings', run_name='__main__')\n",
                     APP_ENV_FILE=str(path))
    assert out.returncode in (1, 2), out.stdout
    assert SECRET not in out.stdout + out.stderr and "Traceback" not in out.stderr


@pytest.mark.parametrize("case", ["missing", "empty name", "dead link", "folder"])
def test_the_script_never_says_ok_about_a_file_it_did_not_read(tmp_path, case):
    path = tmp_path / "settings.env"
    if case == "dead link":
        path.symlink_to(tmp_path / "gone.env")
    if case == "folder":
        path.mkdir()
    out = run_python("import runpy, sys\nsys.argv = ['check_settings']\n"
                     "runpy.run_module('scripts.check_settings', run_name='__main__')\n",
                     APP_ENV_FILE="" if case == "empty name" else str(path))
    assert out.returncode == 2 and "NO SETTINGS FILE FOUND" in out.stdout, out.stdout
    assert "OK" not in out.stdout


def test_the_script_without_app_env_file_looks_for_the_apps_own(tmp_path):
    """APP_ENV_FILE unset: backend/.env, here made to point at a folder without one."""
    out = run_python("import os, pathlib, runpy, sys\nos.environ.pop('APP_ENV_FILE')\n"
                     f"import app.settings_file as f\nf.BACKEND_DIR = pathlib.Path({str(tmp_path)!r})\n"
                     "sys.argv = ['check_settings']\n"
                     "runpy.run_module('scripts.check_settings', run_name='__main__')\n")
    assert out.returncode == 2 and str(tmp_path) in out.stdout, out.stdout + out.stderr


def test_the_script_follows_a_link_to_the_real_file(tmp_path):
    (tmp_path / "real.env").write_text("# c\nMAX_STRATEGIES=7\nTT_ACCOUNT_NUMBER=\n")
    (tmp_path / "link.env").symlink_to(tmp_path / "real.env")
    out = run_python("import runpy, sys\nsys.argv = ['check_settings']\n"
                     "runpy.run_module('scripts.check_settings', run_name='__main__')\n",
                     APP_ENV_FILE=str(tmp_path / "link.env"))
    assert out.returncode == 0, out.stdout
    assert "real.env" in out.stdout and "Settings lines read: 2" in out.stdout
