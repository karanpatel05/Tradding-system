"""The Tastytrade probe alerts on a change of state (12-23: a revoked login was silent)."""
from __future__ import annotations

import asyncio

import pytest

from app.broker import status as st

GRANT = ("rejected: Couldn't parse response: {'error_code': 'invalid_grant', "
         "'error_description': 'Grant deactivated'}")
OUTAGE = ("rejected: Couldn't parse response: <HTML><HEAD><TITLE>Error</TITLE></HEAD>"
          "<BODY>An error occurred while processing your request.")


@pytest.fixture
def sent(monkeypatch):
    out = []

    async def alert(kind, message, data=None):
        out.append((kind, message))

    async def journal(message, **kw):
        pass
    from app.services import alerts, journal as journal_mod
    monkeypatch.setattr(alerts, "send_alert", alert)
    monkeypatch.setattr(journal_mod, "log_event", journal)
    return out


def feed(*results):
    async def run():
        for r in results:
            st._note_result(r)
            if st._alert_tasks:
                await asyncio.gather(*list(st._alert_tasks))
    asyncio.run(run())


def test_the_kinds():
    assert st.result_kind(None) is None and st.result_kind("ok") == "ok"
    assert st.result_kind(GRANT) == "grant"
    assert st.result_kind(OUTAGE) == "error" and st.result_kind(st.TIMEOUT_RESULT) == "error"


def test_a_revoked_login_alerts_at_once_and_says_what_to_do(sent):
    feed("ok", GRANT)
    assert len(sent) == 1
    kind, message = sent[0]
    assert kind == "tastytrade_rejected" and "API tab" in message
    assert "grant was revoked or expired" in message        # what is wrong, plainly


def test_the_same_state_never_alerts_twice(sent):
    feed("ok", GRANT, GRANT, GRANT)
    assert len(sent) == 1


def test_one_failed_probe_stays_quiet_two_in_a_row_alert(sent):
    feed("ok", OUTAGE)
    assert sent == []
    feed("ok", OUTAGE, OUTAGE)
    assert len(sent) == 1 and "not answering normally" in sent[0][1]
    assert "<HTML>" in sent[0][1]                           # the reason, trimmed


def test_a_blip_that_recovers_never_alerts(sent):
    feed("ok", OUTAGE, "ok", st.TIMEOUT_RESULT, "ok")
    assert sent == []


def test_recovery_after_an_alert_is_alerted_once(sent):
    feed("ok", OUTAGE, OUTAGE, OUTAGE, "ok", "ok")
    assert [k for k, _ in sent] == ["tastytrade_rejected", "tastytrade_recovered"]


def test_an_outage_then_a_revoked_login_alerts_both(sent):
    feed("ok", OUTAGE, OUTAGE, GRANT)
    assert len(sent) == 2 and "grant was revoked" in sent[1][1]


def test_rejected_at_startup_alerts_too(sent):
    feed(GRANT)
    assert len(sent) == 1


def test_not_configured_never_alerts(sent):
    feed(None, None)
    assert sent == []


@pytest.mark.asyncio
async def test_a_real_probe_result_is_noted(monkeypatch, sent):
    async def do_probe(force):
        return GRANT
    monkeypatch.setattr(st, "_do_probe", do_probe)
    assert await st.probe(force=True) == GRANT
    await asyncio.gather(*list(st._alert_tasks))
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_a_broken_alert_never_breaks_the_probe(monkeypatch):
    async def do_probe(force):
        return GRANT
    monkeypatch.setattr(st, "_do_probe", do_probe)

    def boom(result):
        raise RuntimeError("x")
    monkeypatch.setattr(st, "_note_result", boom)
    assert await st.probe(force=True) == GRANT



def test_the_first_ok_after_startup_is_journaled_once(monkeypatch, sent):
    """After a restart the log's last line may be an old "rejected": say it's connected."""
    lines = []

    async def journal(message, **kw):
        lines.append(message)
    from app.services import journal as journal_mod
    monkeypatch.setattr(journal_mod, "log_event", journal)
    feed("ok", "ok", "ok")
    assert lines == ["Tastytrade connected (checked at startup)."] and sent == []


def test_a_rejection_at_startup_is_alerted_not_journaled_as_connected(monkeypatch, sent):
    lines = []

    async def journal(message, **kw):
        lines.append(message)
    from app.services import journal as journal_mod
    monkeypatch.setattr(journal_mod, "log_event", journal)
    feed(GRANT)
    assert len(sent) == 1 and not any("connected (checked" in m for m in lines)
