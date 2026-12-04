"""QQQ leg trade rows after a partial close: the closed row keeps the full quantity and
the exit blended across all tranches (broker and app fills), and the one-off repair
script fixes rows booked before that, reversibly."""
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


async def _dec4(total_qty):
    """2026-12-04: 51 spreads at 2.71/2.26; Alpaca liquidated 49 at 0.39/0.19, the app
    closed the last 2 at 0.83/0.48."""
    ids = await store.open_leg_trades(KEY, SHORT, LONG, 51, 2.71, 2.26, T0)
    liq = await store.close_leg_trades(ids, {"sell": 0.39, "buy": 0.19}, T_LIQ,
                                       remaining={"sell": 2, "buy": 2}, total_qty=total_qty)
    mid = await _rows(ids)
    last = await store.close_leg_trades(ids, {"sell": 0.83, "buy": 0.48}, T_CLOSE,
                                        total_qty=total_qty)
    return ids, liq + last, mid


def test_final_close_records_full_quantity_and_blended_exit(db):
    ids, booked, mid = asyncio.run(_dec4(51))
    assert [r.quantity for r in mid] == [2, 2]           # open remainder while partly open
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
        await store.close_leg_trades(ids, {"sell": 0.30, "buy": 0.10}, T_CLOSE, total_qty=3)
        return await _rows(ids)
    short, long = asyncio.run(run())
    assert (short.quantity, short.exit_price, short.pnl) == (3, 0.30, 150.0)
    assert (long.quantity, long.exit_price, long.pnl) == (3, 0.10, -90.0)
    assert short.return_pct == round(150.0 / (0.80 * 300), 6)


def test_row_never_shrunk_keeps_its_quantity(db):
    """A record split by hand (e.g. 2026-12-03: 50 + 1 under entry_quantity 51) carries
    no P&L while open, so its close is not inflated to the session's quantity."""
    async def run():
        ids = await store.open_leg_trades(KEY, SHORT, LONG, 1, 2.71, 2.26, T0)
        await store.close_leg_trades(ids, {"sell": 0.83, "buy": 0.48}, T_CLOSE, total_qty=51)
        return await _rows(ids)
    short, long = asyncio.run(run())
    assert (short.quantity, short.exit_price, long.quantity, long.exit_price) == (1, 0.83, 1, 0.48)


def test_without_total_qty_the_row_is_unchanged_from_before(db):
    ids, _, _ = asyncio.run(_dec4(None))
    short, long = asyncio.run(_rows(ids))
    assert (short.quantity, short.exit_price, long.quantity, long.exit_price) == (2, 0.83, 2, 0.48)


def test_script_formula_matches_the_store():
    for side, entry, qty, pnl in (("sell", 2.71, 51, 11744.0), ("buy", 2.26, 51, -10499.0),
                                  ("sell", 0.45, 3, -12.5)):
        assert repair.blended_exit(side, entry, qty, pnl) == store.blended_exit(side, entry, qty, pnl)


# --- repair script -------------------------------------------------------------------
async def _seed_old_shape():
    """Rows as the old code left them: 12-04 shrunk to 2 with the last exit; 12-03 split
    by hand into 50 + 1 records (already consistent); 12-02 a plain 1-lot day."""
    ids = await store.open_leg_trades(KEY, SHORT, LONG, 51, 2.71, 2.26, T0)
    await store.close_leg_trades(ids, {"sell": 0.39, "buy": 0.19}, T_LIQ,
                                 remaining={"sell": 2, "buy": 2})
    await store.close_leg_trades(ids, {"sell": 0.83, "buy": 0.48}, T_CLOSE)
    s4 = await store.create_session(KEY, date(2026, 12, 4), status="closed",
                                    data={"trade_ids": ids, "entry_quantity": 51})
    s4["realized_pnl"] = 1245.0
    await store.save(s4)

    s3c, l3c = "QQQ261203C00650000", "QQQ261203C00651000"
    big = await store.open_leg_trades(KEY, s3c, l3c, 50, 2.19, 1.62, T0)
    await store.close_leg_trades(big, {"sell": 0.14, "buy": 0.06}, T_CLOSE)
    small = await store.open_leg_trades(KEY, s3c, l3c, 1, 2.14, 1.75, T0)
    p3 = await store.close_leg_trades(small, {"sell": 0.14, "buy": 0.06}, T_CLOSE)
    s3 = await store.create_session(KEY, date(2026, 12, 3), status="closed",
                                    data={"trade_ids": small, "entry_quantity": 51})
    s3["realized_pnl"] = p3
    await store.save(s3)

    one = await store.open_leg_trades(KEY, "QQQ261202C00640000", "QQQ261202C00641000",
                                      1, 0.80, 0.40, T0)
    p2 = await store.close_leg_trades(one, {"sell": 0.30, "buy": 0.10}, T_CLOSE)
    s2 = await store.create_session(KEY, date(2026, 12, 2), status="closed",
                                    data={"trade_ids": one, "entry_quantity": 1})
    s2["realized_pnl"] = p2
    await store.save(s2)
    return ids, big, small


def _snapshot(path):
    with sqlite3.connect(path) as c:
        return c.execute("SELECT * FROM trades ORDER BY id").fetchall()


def test_repair_dry_run_apply_revert(db, tmp_path):
    ids, _, _ = asyncio.run(_seed_old_shape())
    before = _snapshot(db)
    conn = repair.connect(str(db))
    changes, notes = repair.plan(conn)
    assert [c["id"] for c in changes] == [ids["sell"], ids["buy"]]
    assert any("2026-12-03" in n and "already add up" in n for n in notes)
    assert [c["new"]["exit_price"] for c in changes] == [0.4073, 0.2014]
    assert _snapshot(db) == before                       # planning writes nothing

    backup = tmp_path / "backup.json"
    repair.apply(conn, changes, str(backup))
    short, long = asyncio.run(_rows(ids))
    assert (short.quantity, short.exit_price, short.pnl) == (51, 0.4073, 11744.0)
    assert (long.quantity, long.exit_price, long.pnl) == (51, 0.2014, -10499.0)
    assert json.loads(backup.read_text())["changes"][0]["old"]["exit_price"] == 0.83
    assert repair.plan(conn)[0] == []                    # idempotent: nothing left

    repair.revert(conn, str(backup))
    conn.close()
    assert _snapshot(db) == before


def test_repair_writes_nothing_if_a_row_changed(db, tmp_path):
    ids, _, _ = asyncio.run(_seed_old_shape())
    conn = repair.connect(str(db))
    changes, _ = repair.plan(conn)
    with conn:
        conn.execute("UPDATE trades SET exit_price = 0.84 WHERE id = ?", (ids["buy"],))
    before = _snapshot(db)
    with pytest.raises(RuntimeError, match="nothing was written"):
        repair.apply(conn, changes, str(tmp_path / "b.json"))
    conn.close()
    assert _snapshot(db) == before                       # the sell row was rolled back


def test_repair_skips_when_leg_pnl_disagrees_with_the_session(db):
    asyncio.run(_seed_old_shape())
    conn = repair.connect(str(db))
    with conn:
        conn.execute("UPDATE qqq_spread_sessions SET realized_pnl = 1000 "
                     "WHERE session_date = '2026-12-04'")
    changes, notes = repair.plan(conn)
    conn.close()
    assert changes == [] and any("2026-12-04" in n and "P&L" in n for n in notes)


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
