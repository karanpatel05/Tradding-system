"""Resends under the final rule (hours of them): a 429 is backed off and retried, never
an outcome (B2); an ambiguous submit (5xx/timeout, unknown_state) is resolved by its
ref and tracked, never left resting untracked (B3)."""
from datetime import timedelta

import pytest

from tests.test_qqq_fast_polling import START, _runner, _TimedBroker
from tests.test_qqq_mid_rule import ENTRY_Q
from tests.test_qqq_spread_runner import LONG, SHORT

# Orders are placed here: this process may write to (a fake) Alpaca (ADR-0029).
pytestmark = pytest.mark.usefixtures("armed")

RATE = {"transmitted": False, "http_status": 429, "detail": "rejected by Alpaca: rate limit"}


class _ScriptedBroker(_TimedBroker):
    """Submit k (1-based) returns script[k] when given, else places the order. A dict
    with "order_id" places that order (a resolved duplicate). Records the ref used."""
    def __init__(self, clock, script=None, lookup=("missing", None)):
        super().__init__(clock)
        self.script, self.lookup, self.calls, self.lookups = script or {}, lookup, [], []

    async def submit_spread(self, s, l, qty, price, opening, ref=None):
        self.calls.append((round((self.clock.now() - START).total_seconds(), 2), price, ref))
        out = self.script.get(len(self.calls))
        if out is None:
            return await super().submit_spread(s, l, qty, price, opening)
        if out.get("transmitted"):
            self.sent_at[out["order_id"]] = self.clock.now()
        return dict(out)

    async def order_by_ref(self, ref):
        self.lookups.append(ref)
        state, o = self.lookup
        if o:
            self.sent_at[o["id"]] = self.clock.now()
        return state, o


def _moving(r):
    """The mid credit rises a cent every second, forcing a resend at 3 s."""
    quotes = {k: dict(v) for k, v in ENTRY_Q.items()}

    async def reprice(attempt):
        quotes[SHORT]["mid"] = round(quotes[SHORT]["mid"] + 0.01, 4)
        return r._entry_price(quotes, SHORT, LONG, attempt)
    return reprice


async def _run(r, b, deadline_s, reprice=None):
    r.broker = b
    first = r._entry_price(ENTRY_Q, SHORT, LONG, 0)

    async def still(attempt):
        return first
    return await r._work_order(SHORT, LONG, 54, first, True, START + timedelta(seconds=deadline_s),
                               reprice or still, cancel_at_deadline=True)


def _runner_1s():
    return _runner(quick_tries=0, hold_seconds=1.0)


# --- B2: a 429 is retried, never an outcome ------------------------------------------------
@pytest.mark.asyncio
async def test_a_429_on_a_resend_backs_off_and_retries_at_the_fresh_mid():
    clock, r = _runner_1s()
    b = _ScriptedBroker(clock, {2: RATE, 3: RATE})        # the 3 s resend is rate-limited twice
    work = await _run(r, b, 20, _moving(r))
    assert work["status"] != "rejected_on_reprice"
    times = [t for t, _, _ in b.calls]
    assert times[:4] == [0, 3.0, 4.0, 6.0]                # backoff 1 s, then 2 s
    assert len(work["order_ids"]) >= 2                    # the resend did go out
    assert all(ref is None for _, _, ref in b.calls[:4])  # refused: fresh refs
    prices = [p for _, p, _ in b.calls[:4]]
    assert prices[2] > prices[1] and prices[3] > prices[2]  # re-priced at the fresh mid


@pytest.mark.asyncio
async def test_a_429_on_the_first_submit_is_retried():
    clock, r = _runner_1s()
    b = _ScriptedBroker(clock, {1: RATE})
    work = await _run(r, b, 10)
    assert [t for t, _, _ in b.calls][:2] == [0, 1.0]
    assert work["order_ids"] and work["status"] == "unfilled_by_deadline"


@pytest.mark.asyncio
async def test_a_real_rejection_still_stops_the_order():
    clock, r = _runner_1s()
    b = _ScriptedBroker(clock, {2: {"transmitted": False, "http_status": 422,
                                    "detail": "rejected by Alpaca: position intent mismatch"}})
    work = await _run(r, b, 20, _moving(r))
    assert work["status"] == "rejected_on_reprice" and len(b.calls) == 2


# --- B3: an ambiguous submit is resolved by its ref -----------------------------------------
UNKNOWN = {"transmitted": False, "unknown_state": True, "ref": "R7",
           "detail": "Alpaca HTTP 503; order state unknown, ref R7"}


@pytest.mark.asyncio
async def test_unknown_state_retries_with_the_same_ref_and_tracks_the_landed_order():
    """The 3 s resend gets a 503 but had landed; the retry with ref R7 resolves to it
    (duplicate client_order_id), it is tracked, and cancelled at the deadline."""
    clock, r = _runner_1s()
    b = _ScriptedBroker(clock, {2: UNKNOWN,
                                3: {"transmitted": True, "order_id": "o-landed", "ref": "R7"}})
    work = await _run(r, b, 12, _moving(r))
    assert b.calls[2][2] == "R7"                          # the same client_order_id
    assert "o-landed" in work["order_ids"]
    assert b.cancels[-1] == 12.0 and work["status"] == "unfilled_by_deadline"


@pytest.mark.asyncio
async def test_unknown_state_until_the_deadline_is_looked_up_and_cancelled():
    """Every retry stays ambiguous; at the deadline the order is looked up by its ref,
    found resting, tracked, and cancelled - never left resting untracked."""
    clock, r = _runner_1s()
    b = _ScriptedBroker(clock, {k: UNKNOWN for k in range(2, 50)},
                        lookup=("found", {"id": "o-ghost", "status": "new"}))
    work = await _run(r, b, 9, _moving(r))
    assert b.lookups == ["R7"] and "o-ghost" in work["order_ids"]
    assert work["status"] == "unfilled_by_deadline" and len(b.cancels) >= 2


@pytest.mark.asyncio
async def test_unknown_state_with_nothing_at_alpaca_ends_cleanly():
    """Nothing landed under ref R7, also 20 s after its last request: the order ends; nothing
    rests, so no alert."""
    clock, r = _runner_1s()
    alerts = []

    async def alert(msg, *a, **k):
        alerts.append(msg)
    r._alert = alert
    b = _ScriptedBroker(clock, {k: UNKNOWN for k in range(2, 50)}, lookup=("missing", None))
    work = await _run(r, b, 9, _moving(r))
    assert set(b.lookups) == {"R7"} and len(b.lookups) >= 20
    assert work["status"] == "rejected_on_reprice" and alerts == []


@pytest.mark.asyncio
async def test_unknown_state_and_a_failed_lookup_alert():
    """The lookup fails at the deadline: the order may have landed, so it is never
    abandoned as "rejected" (CODE REVIEWER S6 on #154): the entry ends
    cancel_unconfirmed with the ref saved for recovery (do_entry alerts once)."""
    clock, r = _runner_1s()
    alerts = []

    async def alert(msg, *a, **k):
        alerts.append(msg)
    r._alert = alert
    b = _ScriptedBroker(clock, {k: UNKNOWN for k in range(2, 50)}, lookup=("error", None))
    work = await _run(r, b, 9, _moving(r))
    assert work["status"] == "cancel_unconfirmed" and work["unresolved_ref"] == "R7"
    # The one alert for this ref comes from do_entry, which keeps it in U (I10; row E8
    # in test_qqq_recovery_table asserts it).
    assert not alerts


# --- the broker pieces ------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("raised, want", [(404, "missing"), (500, "error"), (None, "found")])
async def test_order_by_ref_tells_missing_from_error(monkeypatch, raised, want):
    from app.broker import alpaca_client as ac
    from app.broker.alpaca_client import AlpacaError
    from app.strategies.qqq_credit_spread.broker import AlpacaSpreadBroker

    async def request(method, path, **kw):
        assert path == "/v2/orders:by_client_order_id" and kw["params"]["client_order_id"] == ac.tag("R7")
        if raised:
            raise AlpacaError(raised, "nope")
        return {"id": "o1", "status": "new"}
    monkeypatch.setattr(ac, "request", request)
    state, o = await AlpacaSpreadBroker.order_by_ref(object.__new__(AlpacaSpreadBroker), "R7")
    assert state == want and (o is not None) == (want == "found")


@pytest.mark.asyncio
async def test_a_rejection_reports_its_http_status(monkeypatch):
    from app.broker import alpaca_client as ac, orders
    from app.broker.alpaca_client import AlpacaError
    monkeypatch.setattr(orders, "_observer_blocked", lambda: None)

    async def request(method, path, **kw):
        raise AlpacaError(429, "rate limit exceeded")
    monkeypatch.setattr(ac, "request", request)
    out = await orders._transmit_order({"symbol": "X"}, "R9", "test")
    assert out["transmitted"] is False and out["http_status"] == 429 and "unknown_state" not in out
