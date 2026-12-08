"""QQQ leg trade rows after a partial close: the closed row keeps its own original
quantity and the exit blended across its tranches (broker and app fills), and the
one-off repair script fixes rows booked before that, reversibly and only on evidence."""
import asyncio
import json
import sqlite3
from datetime import date, datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import base
from app.db.models import TradeRecord
from app.strategies.qqq_credit_spread import store
from scripts import repair_qqq_trade_rows as repair

KEY = "qqq_credit_spread"
SHORT, LONG = "QQQ261204C00656000", "QQQ261204C00657000"
T0 = datetime(2026, 12, 4, 15, 30, tzinfo=timezone.utc)
T_LIQ = datetime(2026, 12, 4, 20, 45, tzinfo=timezone.utc)
T_CLOSE = datetime(2026, 12, 4, 20, 50, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "rows.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", poolclass=NullPool)
    monkeypatch.setattr(base, "engine", engine)
    monkeypatch.setattr(base, "SessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    asyncio.run(base.init_db())
    yield path
    asyncio.run(engine.dispose())


async def _rows(ids):
    async with base.session_scope() as s:
        return [await s.get(TradeRecord, ids[side]) for side in ("sell", "buy")]


async def _dec4(originals):
    """2026-12-04: 51 spreads at 2.71/2.26; Alpaca liquidated 49 at 0.39/0.19, the app
    closed the last 2 at 0.83/0.48."""
    ids = await store.open_leg_trades(KEY, SHORT, LONG, 51, 2.71, 2.26, T0)
    liq = await store.close_leg_trades(ids, {"sell": 0.39, "buy": 0.19}, T_LIQ,
                                       remaining={"sell": 2, "buy": 2}, originals=originals)
    mid = await _rows(ids)
    last = await store.close_leg_trades(ids, {"sell": 0.83, "buy": 0.48}, T_CLOSE,
                                        originals=originals)
    return ids, liq + last, mid


def test_final_close_records_full_quantity_and_blended_exit(db):
    originals = {}
    ids, booked, mid = asyncio.run(_dec4(originals))
    assert [r.quantity for r in mid] == [2, 2]           # open remainder while partly open
    assert originals == {str(ids["sell"]): 51, str(ids["buy"]): 51}   # captured, not inferred
    short, long = asyncio.run(_rows(ids))
    assert booked == pytest.approx(1245.0)
    assert (short.status, short.quantity, short.pnl) == ("closed", 51, 11744.0)
    assert (long.status, long.quantity, long.pnl) == ("closed", 51, -10499.0)
    assert (short.exit_price, long.exit_price) == (0.4073, 0.2014)
    for tr, sign in ((short, 1), (long, -1)):
        assert tr.pnl == pytest.approx(sign * (tr.entry_price - tr.exit_price) * 51 * 100,
                                       abs=0.6)
        assert tr.return_pct == round(tr.pnl / (tr.entry_price * 51 * 100), 6)
    assert short.exit_time.replace(tzinfo=timezone.utc) == T_CLOSE


def test_single_close_keeps_its_own_exit(db):
    async def run():
        ids = await store.open_leg_trades(KEY, SHORT, LONG, 3, 0.80, 0.40, T0)
        await store.close_leg_trades(ids, {"sell": 0.30, "buy": 0.10}, T_CLOSE, originals={})
        return await _rows(ids)
    short, long = asyncio.run(run())
    assert (short.quantity, short.exit_price, short.pnl) == (3, 0.30, 150.0)
    assert (long.quantity, long.exit_price, long.pnl) == (3, 0.10, -90.0)
    assert short.return_pct == round(150.0 / (0.80 * 300), 6)


def test_split_row_closed_in_two_tranches_keeps_its_own_quantity(db):
    """Review finding 1: a 2-contract record (one of a 49 + 2 split under a 51-lot
    session) partly closed then finished stays 2 contracts at its own blended exit,
    never the session's 51."""
    async def run():
        ids = await store.open_leg_trades(KEY, SHORT, LONG, 2, 2.00, 1.50, T0)
        originals = {}                                  # the session's leg_quantity map
        await store.close_leg_trades(ids, {"sell": 1.00, "buy": 0.70}, T_LIQ,
                                     remaining={"sell": 1, "buy": 1}, originals=originals)
        await store.close_leg_trades(ids, {"sell": 0.50, "buy": 0.30}, T_CLOSE,
                                     originals=originals)
        return await _rows(ids)
    short, long = asyncio.run(run())
    assert (short.quantity, short.exit_price, short.pnl) == (2, 0.75, 250.0)
    assert (long.quantity, long.exit_price, long.pnl) == (2, 0.5, -200.0)
    assert short.return_pct == round(250.0 / (2.00 * 200), 6)


def test_row_never_shrunk_keeps_its_quantity(db):
    """A record split by hand (e.g. 2026-12-03: 50 + 1) closed in one go keeps its
    quantity whatever the session size."""
    async def run():
        ids = await store.open_leg_trades(KEY, SHORT, LONG, 1, 2.71, 2.26, T0)
        await store.close_leg_trades(ids, {"sell": 0.83, "buy": 0.48}, T_CLOSE,
                                     originals={"999": 51})
        return await _rows(ids)
    short, long = asyncio.run(run())
    assert (short.quantity, short.exit_price, long.quantity, long.exit_price) == (1, 0.83, 1, 0.48)


def test_legacy_shrunk_row_keeps_old_shape_and_unknown_return(db):
    """Review finding 2: with no captured original (rows booked before this change) the
    row keeps its remainder and last exit, and its return is unknown rather than
    lifetime P&L over the last tranche's cost (2,166%)."""
    ids, _, _ = asyncio.run(_dec4(None))
    short, long = asyncio.run(_rows(ids))
    assert (short.quantity, short.exit_price, long.quantity, long.exit_price) == (2, 0.83, 2, 0.48)
    assert (short.pnl, long.pnl) == (11744.0, -10499.0)
    assert short.return_pct is None and long.return_pct is None


def test_script_formula_matches_the_store():
    for side, entry, qty, pnl in (("sell", 2.71, 51, 11744.0), ("buy", 2.26, 51, -10499.0),
                                  ("sell", 0.45, 3, -12.5)):
        assert repair.blended_exit(side, entry, qty, pnl) == store.blended_exit(side, entry, qty, pnl)


# --- repair script -------------------------------------------------------------------
DEC4_EVIDENCE = {"entry_order": {"filled": 51}, "broker_liquidation": {"qty": 49},
                 "closes": [{"stage": "final", "status": "filled", "filled": 2}]}


async def _seed_old_shape(final_buy_exit=0.48, evidence=None):
    """Rows as the old code left them: 12-04 shrunk to 2 with the last exit; 12-03 split
    by hand into 50 + 1 records; 12-02 a plain 1-lot day."""
    ids = await store.open_leg_trades(KEY, SHORT, LONG, 51, 2.71, 2.26, T0)
    p = await store.close_leg_trades(ids, {"sell": 0.39, "buy": 0.19}, T_LIQ,
                                     remaining={"sell": 2, "buy": 2})
    p += await store.close_leg_trades(ids, {"sell": 0.83, "buy": final_buy_exit}, T_CLOSE)
    async with base.session_scope() as s:                # the old code's final-tranche return
        for side, tr in zip(("sell", "buy"), await _rows(ids)):
            row = await s.get(TradeRecord, tr.id)
            sign = 1 if side == "sell" else -1
            last = sign * (row.entry_price - row.exit_price) * 200
            row.return_pct = round(last / (row.entry_price * 200), 6)
    s4 =await store.create_session(KEY, date(2026, 12, 4), status="closed",
                                    data={"trade_ids": ids, "entry_quantity": 51,
                                          **(DEC4_EVIDENCE if evidence is None else evidence)})
    s4["realized_pnl"] = p
    await store.save(s4)

    s3c, l3c = "QQQ261203C00650000", "QQQ261203C00651000"
    big = await store.open_leg_trades(KEY, s3c, l3c, 50, 2.19, 1.62, T0)
    await store.close_leg_trades(big, {"sell": 0.14, "buy": 0.06}, T_CLOSE)
    small = await store.open_leg_trades(KEY, s3c, l3c, 1, 2.14, 1.75, T0)
    p3 = await store.close_leg_trades(small, {"sell": 0.14, "buy": 0.06}, T_CLOSE)
    s3 = await store.create_session(KEY, date(2026, 12, 3), status="closed",
                                    data={"trade_ids": small, "entry_quantity": 51,
                                          "entry_order": {"filled": 1}})
    s3["realized_pnl"] = p3
    await store.save(s3)

    one = await store.open_leg_trades(KEY, "QQQ261202C00640000", "QQQ261202C00641000",
                                      1, 0.80, 0.40, T0)
    p2 = await store.close_leg_trades(one, {"sell": 0.30, "buy": 0.10}, T_CLOSE)
    s2 = await store.create_session(KEY, date(2026, 12, 2), status="closed",
                                    data={"trade_ids": one, "entry_quantity": 1})
    s2["realized_pnl"] = p2
    await store.save(s2)
    return ids


def _snapshot(path):
    with sqlite3.connect(path) as c:
        return c.execute("SELECT * FROM trades ORDER BY id").fetchall()


def _plan(path):
    conn = repair.connect(str(path))
    try:
        return repair.plan(conn)
    finally:
        conn.close()


def test_repair_dry_run_apply_revert(db, tmp_path):
    ids = asyncio.run(_seed_old_shape())
    before = _snapshot(db)
    conn = repair.connect(str(db))
    changes, notes = repair.plan(conn)
    assert [c["id"] for c in changes] == [ids["sell"], ids["buy"]]
    assert any("2026-12-03" in n and "ambiguous" in n for n in notes)
    assert [c["new"]["exit_price"] for c in changes] == [0.4073, 0.2014]
    assert _snapshot(db) == before                       # planning writes nothing

    backup = tmp_path / "backup.json"
    repair.apply(conn, changes, str(backup))
    short, long = asyncio.run(_rows(ids))
    assert (short.quantity, short.exit_price, short.pnl) == (51, 0.4073, 11744.0)
    assert (long.quantity, long.exit_price, long.pnl) == (51, 0.2014, -10499.0)
    saved = json.loads(backup.read_text())["changes"][0]
    assert saved["old"] == {"quantity": 2.0, "exit_price": 0.83, "return_pct": 0.693727}
    assert repair.plan(conn)[0] == []                    # idempotent: nothing left

    repair.revert(conn, str(backup))
    conn.close()
    assert _snapshot(db) == before


def test_repair_skips_an_unpriced_final_fill(db):
    """Review finding 3: a final close booked without a price leaves exit NULL; its
    P&L covers only the earlier fills, so no exit may be invented."""
    ids = asyncio.run(_seed_old_shape())
    with sqlite3.connect(db) as c:
        c.execute("UPDATE trades SET exit_price = NULL WHERE id = ?", (ids["buy"],))
    changes, notes = _plan(db)
    assert changes == []
    assert any("2026-12-04" in n and "no price" in n for n in notes)


def test_repair_accepts_a_zero_exit(db):
    """Zero is a real settlement price, not a missing one."""
    ids = asyncio.run(_seed_old_shape(final_buy_exit=0.0))
    changes, _ = _plan(db)
    assert [c["id"] for c in changes] == [ids["sell"], ids["buy"]]
    assert changes[1]["old"]["exit_price"] == 0.0


def test_repair_skips_split_records_instead_of_overcounting(db):
    """Review finding 4: another 5-contract record per leg under the same 51-lot
    session must not end up as 51 + 5 = 56 contracts per leg."""
    asyncio.run(_seed_old_shape())

    async def extra():
        await store.open_leg_trades(KEY, SHORT, LONG, 5, 2.71, 2.26, T0)
    asyncio.run(extra())
    changes, notes = _plan(db)
    assert changes == []
    assert any("2026-12-04" in n and "ambiguous" in n for n in notes)


@pytest.mark.parametrize("evidence, reason", [
    ({"entry_order": {"filled": 50}, "broker_liquidation": {"qty": 49},
      "closes": [{"filled": 2}]}, "entry order filled 50"),
    ({"entry_order": {"filled": 51}, "closes": [{"filled": 2}]}, "tranches add up to 2"),
])
def test_repair_needs_the_sessions_tranche_evidence(db, evidence, reason):
    asyncio.run(_seed_old_shape(evidence=evidence))
    changes, notes = _plan(db)
    assert changes == [] and any(reason in n for n in notes)


def test_repair_skips_when_leg_pnl_disagrees_with_the_session(db):
    asyncio.run(_seed_old_shape())
    with sqlite3.connect(db) as c:
        c.execute("UPDATE qqq_spread_sessions SET realized_pnl = 1000 "
                  "WHERE session_date = '2026-12-04'")
    changes, notes = _plan(db)
    assert changes == [] and any("2026-12-04" in n and "P&L" in n for n in notes)


@pytest.mark.parametrize("column, value", [
    ("exit_price", 0.84), ("return_pct", 0.5), ("entry_price", 2.70),
    ("strategy_key", "other"), ("pnl", 1.0),
])
def test_apply_writes_nothing_if_any_guarded_field_changed(db, tmp_path, column, value):
    """Review finding 5: every relevant field is guarded and a miss on the second row
    rolls back the first."""
    ids = asyncio.run(_seed_old_shape())
    conn = repair.connect(str(db))
    changes, _ = repair.plan(conn)
    with conn:
        conn.execute(f"UPDATE trades SET {column} = ? WHERE id = ?", (value, ids["buy"]))
    before = _snapshot(db)
    with pytest.raises(RuntimeError, match="nothing was written"):
        repair.apply(conn, changes, str(tmp_path / "b.json"))
    conn.close()
    assert _snapshot(db) == before


def test_revert_never_erases_a_later_correction(db, tmp_path):
    """Review finding 5: a row changed after the repair (here its return) is not
    overwritten by --revert, and neither is the other row."""
    ids = asyncio.run(_seed_old_shape())
    conn = repair.connect(str(db))
    changes, _ = repair.plan(conn)
    backup = tmp_path / "b.json"
    repair.apply(conn, changes, str(backup))
    with conn:
        conn.execute("UPDATE trades SET return_pct = 0.85 WHERE id = ?", (ids["buy"],))
    after = _snapshot(db)
    with pytest.raises(RuntimeError, match="nothing was written"):
        repair.revert(conn, str(backup))
    conn.close()
    assert _snapshot(db) == after


def test_repair_cli_never_creates_a_database(tmp_path):
    missing = tmp_path / "nope.db"
    with pytest.raises(SystemExit):
        repair.main(["--db", str(missing)])
    assert not missing.exists()


def test_repair_cli_dry_run_by_default(db, capsys):
    asyncio.run(_seed_old_shape())
    before = _snapshot(db)
    assert repair.main(["--db", str(db)]) == 0
    assert "dry run" in capsys.readouterr().out
    assert _snapshot(db) == before
