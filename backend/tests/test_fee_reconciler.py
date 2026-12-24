"""The next-day fee true-up (ADR-0012): idempotent bookings into strategy_fee_actuals,
terminal days only, status rules, and the P&L views' arithmetic (no double count)."""
import asyncio
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.base import init_db, session_scope
from app.db.models import StrategyFeeActual
from app.services import fee_reconciler as fr
from tests.test_fee_actuals import DAY, FEES, FILLS, OWNERS

NEXT_MORNING = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)      # today = 12-08 ET
WEEK_LATER = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/fees.db", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(init_db())
    yield
    asyncio.run(engine.dispose())


@pytest.fixture
def alpaca(monkeypatch):
    """Stub activities reader: ``state["fees"]`` is what Alpaca has posted so far."""
    state = {"fees": list(FEES), "fills": list(FILLS), "reads": []}

    async def read(types, *, on=None, after=None, until=None):
        state["reads"].append((types, on, after, until))
        if types == ("FILL",):
            return [f for f in state["fills"] if f["transaction_time"].startswith(on.isoformat())]
        return list(state["fees"])

    async def estimated(key, day):
        return {"xsp_iron_fly": 50.0, "qqq_credit_spread": 0.0}.get(key, 0.0)

    monkeypatch.setattr(fr, "account_activities", read)
    monkeypatch.setattr(fr, "estimated_fees", estimated)
    return state


def _rows():
    async def q():
        async with session_scope() as s:
            return {r.strategy_key: r for r in (await s.execute(select(StrategyFeeActual))).scalars()}
    return asyncio.run(q())


def test_books_each_strategy_once_and_a_rerun_changes_nothing(db, alpaca):
    first = asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
    assert first["xsp_iron_fly"]["status"] == "complete"
    assert first["xsp_iron_fly"]["estimated"] == 50.0
    assert first["xsp_iron_fly"]["actual"] == pytest.approx(30.7, abs=0.15)
    assert first["qqq_credit_spread"]["actual"] == pytest.approx(8.9, abs=0.15)
    before = {k: (r.actual, r.status, dict(r.fee_ids), r.booked_at) for k, r in _rows().items()}
    # the same rows again (a re-run, a restart): identical, never added to
    alpaca["fees"] = alpaca["fees"] + alpaca["fees"]
    asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
    after = {k: (r.actual, r.status, dict(r.fee_ids), r.booked_at) for k, r in _rows().items()}
    assert after == before
    assert len(_rows()) == 2


def test_missing_types_stay_pending_then_book_at_the_cutoff(db, alpaca):
    alpaca["fees"] = [f for f in FEES if f["activity_sub_type"] in ("ICF", "EPI", "OCC")]
    out = asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
    assert out["xsp_iron_fly"]["status"] == "pending"
    assert _rows()["xsp_iron_fly"].booked_at is None
    out = asyncio.run(fr.reconcile_day(DAY, OWNERS, now=WEEK_LATER))
    assert out["xsp_iron_fly"]["status"] == "cutoff"


def test_a_late_row_updates_actual_and_keeps_the_status(db, alpaca):
    asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
    was = _rows()["qqq_credit_spread"]
    late = {**FEES[-1], "id": "20261207000000000::late", "activity_sub_type": "OCC",
            "net_amount": "-1.30"}
    alpaca["fees"] = alpaca["fees"] + [late]
    asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
    now = _rows()["qqq_credit_spread"]
    assert now.status == was.status == "complete"
    assert now.booked_at == was.booked_at
    assert now.actual > was.actual


def test_fee_rows_of_other_dates_in_the_window_are_ignored(db, alpaca):
    other = {**FEES[0], "id": "20261208000000000::x", "date": "2026-12-08"}
    alpaca["fees"] = alpaca["fees"] + [other]
    asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
    assert all("20261208" not in fid for fid in _rows()["xsp_iron_fly"].fee_ids)


def test_never_books_today(db, alpaca):
    with pytest.raises(ValueError):
        asyncio.run(fr.reconcile_day(date(2026, 12, 8), OWNERS, now=NEXT_MORNING))


def test_stored_fee_rows_carry_no_account_number(db, alpaca):
    acct = {**FEES[-1], "id": "20261207000000000::cat2", "description": "CAT fee by 123ABC",
            "account_id": "secret"}
    alpaca["fees"] = alpaca["fees"] + [acct]
    asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
    stored = repr({k: r.fee_ids for k, r in _rows().items()})
    assert "123ABC" not in stored and "secret" not in stored


def test_the_views_add_the_difference_never_both():
    ups = {("xsp_iron_fly", "2026-12-07"): {"estimated": 50.0, "actual": 30.7, "status": "complete"}}
    days = {"2026-12-07": {"date": "2026-12-07", "pnl": 120.0, "status": "settled"},
            "2026-12-08": {"date": "2026-12-08", "pnl": -10.0, "status": "closed"},
            "2026-12-09": {"date": "2026-12-09", "pnl": None, "status": "skipped"}}
    out = fr.apply_to_days("xsp_iron_fly", days, ups)
    assert out["2026-12-07"]["pnl"] == 139.3                          # 120 + (50 - 30.7)
    # fees = the amount behind the net (Alpaca's actual once booked); gross = net + fees.
    assert out["2026-12-07"]["fees_status"] == "actual"
    assert out["2026-12-07"]["fees"] == 30.7 and out["2026-12-07"]["gross"] == 170.0
    assert out["2026-12-07"]["gross"] - out["2026-12-07"]["fees"] == pytest.approx(139.3)
    assert out["2026-12-08"] == {**days["2026-12-08"], "fees": None,
                                 "fees_status": "estimated", "gross": None}
    assert out["2026-12-09"] == {**days["2026-12-09"], "fees": None,
                                 "fees_status": "estimated", "gross": None}
    assert fr.apply_to_days("qqq_credit_spread", days, ups)["2026-12-07"]["pnl"] == 120.0
    assert fr.day_adjustments(ups) == {"2026-12-07": 19.3}


def test_only_booked_days_reach_the_views(db, alpaca):
    alpaca["fees"] = [f for f in FEES if f["activity_sub_type"] == "OCC"]
    asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))      # pending
    assert asyncio.run(fr.trueups()) == {}
    alpaca["fees"] = list(FEES)
    asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
    assert set(asyncio.run(fr.trueups())) == {("xsp_iron_fly", "2026-12-07"),
                                              ("qqq_credit_spread", "2026-12-07")}


def test_a_pass_reads_terminal_weekdays_only(db, alpaca, monkeypatch):
    async def owners():
        return OWNERS
    monkeypatch.setattr(fr.fa, "load_fill_owners", owners)
    out = asyncio.run(fr.reconcile_pending(now=NEXT_MORNING))
    assert list(out) == ["2026-12-07"]
    fill_days = {on for types, on, _, _ in alpaca["reads"] if types == ("FILL",)}
    assert date(2026, 12, 8) not in fill_days                         # today
    assert all(d.weekday() < 5 for d in fill_days)


def test_the_same_day_estimates_are_the_measured_actuals():
    """ADR-0012: XSP books ~$0.61 per contract per fill (12-07 paper actuals,
    alpaca-fees-2026-12-08.md)."""
    from types import SimpleNamespace

    from app.config import Settings
    from app.strategies.iron_fly.params import IronFlyParams

    assert Settings.model_fields["xsp_fly_fees_per_contract"].default == 0.61
    s = SimpleNamespace(**{k: f.default for k, f in Settings.model_fields.items()})
    assert IronFlyParams.for_xsp(s).fees_per_contract == 0.61


def test_a_share_that_vanished_on_a_re_read_is_dropped(db, alpaca):
    """Re-read fee ids are re-split from scratch: if an ORF row no longer splits to
    QQQ (its fills turned out not to be the app's), QQQ's stored share goes."""
    asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
    assert "20261207000000000::orf" in _rows()["qqq_credit_spread"].fee_ids
    alpaca["fills"] = [f for f in FILLS if not f["symbol"].startswith("QQQ")] + [
        {**f, "order_id": "someone-else"} for f in FILLS if f["symbol"].startswith("QQQ")]
    asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
    assert "20261207000000000::orf" not in _rows()["qqq_credit_spread"].fee_ids


def test_no_passes_in_market_hours():
    et = fr.ET
    assert fr.in_market_hours(datetime(2026, 12, 8, 10, 0, tzinfo=et))
    assert fr.in_market_hours(datetime(2026, 12, 8, 16, 14, tzinfo=et))
    assert not fr.in_market_hours(datetime(2026, 12, 8, 16, 15, tzinfo=et))
    assert not fr.in_market_hours(datetime(2026, 12, 8, 9, 29, tzinfo=et))
    assert not fr.in_market_hours(datetime(2026, 12, 12, 11, 0, tzinfo=et))     # Saturday


def test_a_fee_credit_is_never_booked_as_a_cost():
    from app.services import fee_actuals as fa
    bases = fa.fill_bases(FILLS, DAY, OWNERS)
    refund = {"id": "r1", "activity_type": "FEE", "activity_sub_type": "OCC",
              "date": "2026-12-07", "net_amount": "1.30"}
    assert fa.allocate(refund, bases) == {}


def test_monitor_skips_passes_in_market_hours(monkeypatch):
    """The wiring: monitor_fees runs no pass at 11:00 ET, one at 17:00 ET."""
    calls = []

    async def pass_():
        calls.append(1)

    class Stop(Exception):
        pass

    async def one_sleep(_):
        raise Stop

    monkeypatch.setattr(fr, "reconcile_pending", pass_)
    monkeypatch.setattr(fr.asyncio, "sleep", one_sleep)
    for hour, expected in ((11, 0), (17, 1)):
        calls.clear()
        monkeypatch.setattr(fr, "in_market_hours", lambda now=None, h=hour: 9 <= h < 16)
        with pytest.raises(Stop):
            asyncio.run(fr.monitor_fees())
        assert len(calls) == expected



def test_booked_is_logged_only_when_something_changes(db, alpaca, caplog):
    """12-18: an unchanged day re-read every pass logged "Fees ... booked" each time."""
    def booked():
        return [r.getMessage() for r in caplog.records if " booked: " in r.getMessage()]
    with caplog.at_level("INFO", logger=fr.logger.name):
        asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
        assert len(booked()) == 1
        for _ in range(3):                                   # unchanged re-reads
            out = asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
        assert len(booked()) == 1 and set(out) == {"xsp_iron_fly", "qqq_credit_spread"}
        late = {**FEES[-1], "id": "20261207000000000::late", "activity_sub_type": "OCC",
                "net_amount": "-1.30"}
        alpaca["fees"] = alpaca["fees"] + [late]               # a late row: one more line
        asyncio.run(fr.reconcile_day(DAY, OWNERS, now=NEXT_MORNING))
        assert len(booked()) == 2 and "qqq_credit_spread" in booked()[-1]
