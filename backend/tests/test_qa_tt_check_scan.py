"""How the concurrent-Tastytrade-session check (scripts/qa/tt_concurrent_session_check.py,
ADR-0009 item 5) reads the live service's log. A drop with close reason 1012 "Service
Restart" (Tastytrade restarting its streaming server) is recorded only. Any other drop
aborts the check. The script reads no credentials in these tests."""
from __future__ import annotations

import importlib.util
import types
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "qa" / "tt_concurrent_session_check.py"
_spec = importlib.util.spec_from_file_location("tt_check", SCRIPT)
chk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chk)

DROP = "WARNING:trading.tt_streamer:DXLink connection dropped; reconnecting on next read"
TB = ["  + Exception Group Traceback (most recent call last):",
      '  |   File "streamer.py", line 146, in _run',
      "  |     async with DXLinkStreamer(session) as dx:",
      '      |   File "httpx_ws/_api.py", line 852, in receive',
      "      |     raise WebSocketDisconnect(event.code, event.reason)"]


def close(name: str, code: int, reason: str) -> str:
    return (f"      | httpx_ws._exceptions.WebSocketDisconnect: "
            f"(<CloseReason.{name}: {code}>, '{reason}')")


RESTART = close("SERVICE_RESTART", 1012, "Service Restart")
POLICY = close("POLICY_VIOLATION", 1008, "Too many sessions")
LEDGER = "INFO:trading.broker.ledger:Ledger: Alpaca expiration close retires 51"


def watch():
    return chk.Watch(types.SimpleNamespace())


def test_the_dec4_service_restart_drop_is_recorded_not_counted():
    """The real shape of the 2026-12-04 09:34:30 drop: close reason ~70 lines into
    its traceback, then unrelated records."""
    w = watch()
    w.scan([DROP, *TB * 14, RESTART, "      +------------------------------------", LEDGER], 100.0)
    assert len(w.service_restarts) == 1 and "SERVICE_RESTART 1012" in w.service_restarts[0][1]
    assert w.log_hits == []


def test_a_drop_with_another_close_reason_counts():
    w = watch()
    w.scan([DROP, *TB, POLICY], 100.0)
    assert w.service_restarts == []
    assert len(w.log_hits) == 1 and "POLICY_VIOLATION 1008" in w.log_hits[0][1]


def test_the_close_reason_may_arrive_in_a_later_read():
    w = watch()
    w.scan([DROP, *TB[:2]], 100.0)
    w.scan([*TB[2:], RESTART], 105.0)
    assert len(w.service_restarts) == 1 and w.log_hits == []


def test_an_unrelated_close_line_after_the_traceback_never_relabels_a_drop():
    """CODE REVIEWER's edge: a non-1012 drop whose traceback holds no close reason,
    then another websocket's 1012 line. The drop counts; the stray line is ignored."""
    w = watch()
    w.scan([DROP, *TB, LEDGER, RESTART], 100.0)
    assert w.service_restarts == []
    assert len(w.log_hits) == 1 and "no close reason in its traceback" in w.log_hits[0][1]


def test_a_stray_close_line_with_no_drop_is_ignored():
    w = watch()
    w.scan([LEDGER, RESTART, POLICY], 100.0)
    assert w.service_restarts == [] and w.log_hits == []


def test_a_drop_whose_traceback_never_ends_counts_after_the_wait():
    w = watch()
    w.scan([DROP, *TB], 100.0)
    w.scan([], 100.0 + chk.CLOSE_WAIT_S - 1)
    assert w.log_hits == []
    w.scan([], 100.0 + chk.CLOSE_WAIT_S + 1)
    assert len(w.log_hits) == 1 and "no close reason found" in w.log_hits[0][1]


def test_only_tastytrade_lines_count():
    w = watch()
    w.scan(["ERROR:trading.broker.alpaca_client:alpaca 429 Too Many Requests",
            "WARNING:trading.tastytrade.session:401 Unauthorized"], 100.0)
    assert [line for _, line in w.log_hits] == ["WARNING:trading.tastytrade.session:401 Unauthorized"]
