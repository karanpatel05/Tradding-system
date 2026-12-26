"""A kill that leaves a short option without its long says exactly that, at once: in the
reply and as an error alert. What the kill sends is unchanged."""
import asyncio

import pytest

from app.engine import kill_exposure
from app.engine import kill_followup as kf
from app.services import alerts
from tests.test_kill_keeps_held_records import C663, C664, _kill, _spread, x  # noqa: F401
from tests.test_qqq_expiry import broker  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("armed")        # these press Kill (ADR-0029)


async def _alerts(x):  # noqa: F811
    await asyncio.gather(*list(kf._bg))
    return [m for kind, m in x.state["alerts"] if kind == "kill_naked_short"]


@pytest.mark.asyncio
async def test_the_long_sold_and_the_buy_back_refused(x, monkeypatch):  # noqa: F811
    from app.broker import alpaca_client as ac
    await _spread(x)
    real = ac.request

    async def request(method, path, *, json=None, **kw):
        if method == "POST" and json["symbol"] == C663:
            raise ac.AlpacaError(422, "made-up refusal")
        return await real(method, path, json=json, **kw)
    monkeypatch.setattr(ac, "request", request)
    out = await _kill()
    assert x.sent == [(C664, "sell", 1)]                   # unchanged: the long still goes
    line = out["followup"][0]
    assert line == (f"DANGER: the short QQQ call {C663} x1 is still open without its "
                    f"protection, so its loss is not limited. No buy-back is working: close "
                    f"it at Alpaca now.")
    assert out["followup_alerted"][0] is True and len(out["followup"]) == len(out["followup_alerted"])
    assert [line in m for m in await _alerts(x)] == [True]


@pytest.mark.asyncio
async def test_a_buy_back_still_working_says_cancel_it_first(x):  # noqa: F811
    """Closing by hand on top of a working buy-back would buy twice."""
    await _spread(x)
    x.fill = {C663: 0}
    out = await _kill()
    assert "still open without its protection" in out["followup"][0]
    assert "cancel it there first" in out["followup"][0]


@pytest.mark.asyncio
async def test_a_long_that_is_being_sold_is_no_protection(x):  # noqa: F811
    await _spread(x)
    x.fill = {C663: 0, C664: 0}
    out = await _kill()
    assert out["followup"][0].startswith("WARNING: both closes are still working")
    assert C663 in out["followup"][0] and len(await _alerts(x)) == 1
    x.state["orders"]["k1"]["status"] = "canceled"         # the buy-back is gone, the sale isn't
    (line,) = await kill_exposure.naked_shorts()
    assert line.startswith("DANGER") and "its protection is being sold" in line


@pytest.mark.asyncio
@pytest.mark.parametrize("bought, sold, left", [(0, 2, 3), (1, 2, 2), (0, 1, 3)])
async def test_part_of_the_protection_gone_is_danger_at_once(x, bought, sold, left):  # noqa: F811
    """QQQ LIVE: both closes still work, but some shorts have already lost their long."""
    await _spread(x, qty=3)
    x.fill = {C663: bought, C664: sold}
    line = (await _kill())["followup"][0]
    assert line.startswith("DANGER") and f"{C663} x{left}" in line
    assert "only part of its protection left" in line


@pytest.mark.asyncio
async def test_several_contracts_still_fully_covered_is_the_calm_warning(x):  # noqa: F811
    await _spread(x, qty=3)
    x.fill = {C663: 1, C664: 1}
    assert (await _kill())["followup"][0].startswith("WARNING: both closes are still working")


@pytest.mark.asyncio
async def test_only_the_uncovered_contracts_count(x):  # noqa: F811
    await _spread(x, qty=3)
    x.fill = {C663: 1, C664: 3}
    out = await _kill()
    assert f"{C663} x2 is still open without" in out["followup"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("fill, mode", [({}, "ok"), ({C664: 0}, "ok"), ({}, "refuse")],
                         ids=["all flat", "only the long left", "whole spread left"])
async def test_no_false_alarm(x, fill, mode):  # noqa: F811
    await _spread(x)
    x.fill, x.mode = fill, mode
    out = await _kill()
    assert not any("DANGER" in line for line in out["followup"])
    assert await _alerts(x) == []


@pytest.mark.asyncio
async def test_it_is_said_again_a_minute_later_and_not_once_filled(x):  # noqa: F811
    await _spread(x)
    x.fill = {C663: 0}
    await _kill()
    await kf.second_pass(0)
    assert len(await _alerts(x)) == 2
    x.land("k1", 1)
    await kf.second_pass(0)
    assert len(await _alerts(x)) == 2


@pytest.mark.asyncio
async def test_alpaca_unreadable_or_hanging_never_breaks_the_kill(x, monkeypatch):  # noqa: F811
    await _spread(x)
    x.mode = "down"
    out = await _kill()
    assert out["fully_flat"] is False and not any("DANGER" in f for f in out["followup"])

    async def hang():
        await asyncio.sleep(3600)
    monkeypatch.setattr(kill_exposure, "naked_shorts", hang)
    monkeypatch.setattr(kill_exposure, "CHECK_WAIT", 0.01)
    assert await kill_exposure.check_and_alert() == []


@pytest.mark.asyncio
async def test_the_alert_is_an_error_in_the_journal(monkeypatch):
    seen = []

    async def log_event(message, **kw):
        seen.append(kw["level"])
    monkeypatch.setattr(alerts, "log_event", log_event)
    await alerts._journal_channel(kill_exposure.ALERT_KIND, "x", None)
    assert seen == ["error"]
