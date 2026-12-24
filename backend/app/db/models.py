"""ORM models: strategy state, trades, logs, journal notes.

Portable across SQLite (dev) and PostgreSQL (prod) — uses the generic ``JSON``
type and timezone-aware datetimes.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import (JSON, BigInteger, Boolean, Date, DateTime, Float, Integer, String, Text,
                        UniqueConstraint, event)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class MinuteArchiveSymbol(Base):
    """First eligible and last fully archived New York session for one symbol."""

    __tablename__ = "minute_archive_symbols"
    symbol: Mapped[str] = mapped_column(String(10), primary_key=True)
    first_day: Mapped[date | None] = mapped_column(Date)
    completed_day: Mapped[date | None] = mapped_column(Date)


class MinuteBar(Base):
    """Provider OHLCV for one exchange minute, keyed by UTC start in milliseconds."""

    __tablename__ = "market_bars_1m"
    symbol: Mapped[str] = mapped_column(String(10), primary_key=True)
    time: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float)


class StrategyState(Base):
    """Runtime state for each of the 5 strategies (the definition lives in the
    code registry; this row holds mutable state)."""

    __tablename__ = "strategy_state"

    key: Mapped[str] = mapped_column(String(32), primary_key=True)  # e.g. "strategy_1"
    name: Mapped[str] = mapped_column(String(128))
    ready: Mapped[bool] = mapped_column(Boolean, default=False)
    # idle | scanning | active | stopped
    status: Mapped[str] = mapped_column(String(16), default="idle")
    selected_symbol: Mapped[str | None] = mapped_column(String(16), nullable=True)
    capital_allocation: Mapped[float] = mapped_column(Float, default=0.0)
    contracts: Mapped[int] = mapped_column(Integer, default=1)
    tc_tickers: Mapped[list] = mapped_column(JSON, default=list, nullable=False)  # [{ticker, contracts}] for multi-ticker TC
    # Trade-direction mode for the multi-position crossover: long | short | both.
    # Gates which sides may OPEN new positions (existing positions ride their own
    # exits). Backtest accepts the same modes via the ``direction`` override.
    direction: Mapped[str] = mapped_column(String(8), default="both")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


@event.listens_for(StrategyState, "init")
def _tc_tickers_default(target, args, kwargs):
    kwargs.setdefault("tc_tickers", [])


class TradeRecord(Base):
    """A single trade (open and, once closed, exit/P&L). Calendar P&L aggregates
    these by the date of ``exit_time``."""

    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_key: Mapped[str] = mapped_column(String(32), index=True)
    account_number: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 32: OCC option symbols are 18+ chars (QQQ261123C00660000); a truncated symbol
    # would never match the Alpaca ledger in reconciliation.
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    side: Mapped[str] = mapped_column(String(8))  # buy | sell
    quantity: Mapped[float] = mapped_column(Float, default=0.0)
    entry_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    return_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop: Mapped[float | None] = mapped_column(Float, nullable=True)    # SL set at entry
    target: Mapped[float | None] = mapped_column(Float, nullable=True)  # TP set at entry
    status: Mapped[str] = mapped_column(String(8), default="open")  # open | closed
    # Broker bracket (OTOCO) complex-order id, so a live restart can re-link the
    # resting stop/target to this trade. None in paper mode.
    broker_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # True only when the entry order was actually transmitted to Alpaca; reconciliation
    # compares just these against the app-owned ledger (simulated trades are ignored).
    transmitted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class LogEntry(Base):
    """Structured log of every action / signal / trade / decision."""

    __tablename__ = "logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    level: Mapped[str] = mapped_column(String(8), default="info")
    # action | signal | trade | decision | system
    category: Mapped[str] = mapped_column(String(16), default="action", index=True)
    strategy_key: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    symbol: Mapped[str | None] = mapped_column(String(16), nullable=True)
    message: Mapped[str] = mapped_column(Text)
    data: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class JournalNote(Base):
    """Free-text note attached to a calendar day."""

    __tablename__ = "journal_notes"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    text: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class OptionPositionRecord(Base):
    """A live multi-leg options position (e.g. Triple Calendar), JSON-serialized so a
    restart can resume management. One open record per strategy at a time."""

    __tablename__ = "option_positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_key: Mapped[str] = mapped_column(String(32), index=True)
    underlying: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(8), default="open")  # open | closed
    paper: Mapped[bool] = mapped_column(Boolean, default=True)
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    exit_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    net_debit: Mapped[float] = mapped_column(Float, default=0.0)
    contracts: Mapped[int] = mapped_column(Integer, default=1)
    pnl: Mapped[float | None] = mapped_column(Float, nullable=True)
    calendars: Mapped[list] = mapped_column(JSON, default=list)   # [{strike, sell, buy}]
    order_ids: Mapped[list] = mapped_column(JSON, default=list)
    # Live valuation, refreshed by the manage loop each tick (no extra IBKR calls — it
    # reuses the value it already computes for target/stop). Null until first valued.
    last_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_pnl_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_spot: Mapped[float | None] = mapped_column(Float, nullable=True)
    valued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BuilderPositionRecord(Base):
    """A user-built, tracked-only (paper) multi-leg options trade. No orders are ever
    transmitted; a monitor revalues it from live mids and paper-closes on target/stop."""

    __tablename__ = "builder_positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    underlying: Mapped[str] = mapped_column(String(16))
    legs: Mapped[list] = mapped_column(JSON, default=list)   # canonical leg dicts
    net_debit: Mapped[float] = mapped_column(Float, default=0.0)  # per 1x; debit>0, credit<0
    iv: Mapped[float] = mapped_column(Float, default=0.25)   # IV used for the saved payoff
    contracts: Mapped[int] = mapped_column(Integer, default=1)  # whole-structure P&L multiplier
    target_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(8), default="open")  # open | closed
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    exit_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(8), nullable=True)  # target|stop|manual
    pnl: Mapped[float | None] = mapped_column(Float, nullable=True)          # realized $ at close
    last_value: Mapped[float | None] = mapped_column(Float, nullable=True)   # per 1x
    last_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)     # $ unrealized
    last_pnl_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    valued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SystemFlag(Base):
    """Persisted flags for strategy halts and maintenance tasks."""

    __tablename__ = "system_flags"

    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    on: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class OrderIntent(Base):
    """Durable record of an order we intend to / did transmit, written BEFORE
    transmit so a reconnect dedupes by ref/permId instead of resubmitting."""

    __tablename__ = "order_intents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_order_ref: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    strategy_key: Mapped[str] = mapped_column(String(32), index=True)
    symbol: Mapped[str] = mapped_column(String(16), index=True)
    intent: Mapped[str] = mapped_column(String(16))      # enter_long | exit_long | ...
    quantity: Mapped[int] = mapped_column(Integer, default=0)
    perm_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # submitting | working | filled | cancelled | rejected
    status: Mapped[str] = mapped_column(String(12), default="submitting")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class WorkerState(Base):
    """Durable snapshot of a worker's in-memory State so a restart resumes mid-trade."""

    __tablename__ = "worker_state"

    strategy_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    managed_symbol: Mapped[str | None] = mapped_column(String(16), nullable=True)
    armed: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    open_trade_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_bar_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class IronFlySession(Base):
    """One SPY 0DTE iron-fly trading day. The unique (strategy_key, session_date) row is
    the idempotency key: written as ``entering`` BEFORE any order, so a day is never
    entered twice and a restart recovers open legs and their stop levels from ``legs``.
    Each filled leg is also an ordinary ``TradeRecord`` (``legs[i].trade_id``)."""

    # Table and constraint keep their original (XSP-era) names: renaming them would need
    # a migration of the live database for no behavioural gain.
    __tablename__ = "xsp_fly_sessions"
    __table_args__ = (UniqueConstraint("strategy_key", "session_date",
                                       name="uq_xsp_fly_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_key: Mapped[str] = mapped_column(String(32), index=True)
    session_date: Mapped[date] = mapped_column(Date, index=True)
    # entering | open | settled | closed | skipped | missed | failed | killed | error
    status: Mapped[str] = mapped_column(String(16), default="entering")
    reason: Mapped[str] = mapped_column(Text, default="")
    mode: Mapped[str] = mapped_column(String(8), default="sim")
    ticker: Mapped[str] = mapped_column(String(8), default="SPY")
    expiry: Mapped[date | None] = mapped_column(Date, nullable=True)
    close_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    spot_at_entry: Mapped[float | None] = mapped_column(Float, nullable=True)
    body_strike: Mapped[float | None] = mapped_column(Float, nullable=True)
    contracts: Mapped[int] = mapped_column(Integer, default=0)
    mid_credit: Mapped[float | None] = mapped_column(Float, nullable=True)   # at decision
    net_credit: Mapped[float | None] = mapped_column(Float, nullable=True)   # filled, per 1x
    max_loss: Mapped[float | None] = mapped_column(Float, nullable=True)     # $ total
    legs: Mapped[list] = mapped_column(JSON, default=list)
    fills: Mapped[list] = mapped_column(JSON, default=list)
    extra_pnl: Mapped[float] = mapped_column(Float, default=0.0)   # $ gross, unwinds
    fees: Mapped[float] = mapped_column(Float, default=0.0)        # $ total
    realized_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)  # $ net
    settlement_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    daily_loss_breached: Mapped[bool] = mapped_column(Boolean, default=False)
    reconciliation: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    entry_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class QqqSpreadSession(Base):
    """One QQQ first-hour credit-spread trading day (in-app, Alpaca PAPER). The unique
    (strategy_key, session_date) row is the idempotency key: written BEFORE any order,
    so a day is never entered twice; ``data`` carries the signal, orders, checkpoint
    decision and closes, and the leg TradeRecord ids."""

    __tablename__ = "qqq_spread_sessions"
    __table_args__ = (UniqueConstraint("strategy_key", "session_date",
                                       name="uq_qqq_spread_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_key: Mapped[str] = mapped_column(String(32), index=True)
    session_date: Mapped[date] = mapped_column(Date, index=True)
    # pending | entering | open | closing | closed | skipped | missed | failed | error
    status: Mapped[str] = mapped_column(String(16), default="pending")
    reason: Mapped[str] = mapped_column(Text, default="")
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    realized_pnl: Mapped[float | None] = mapped_column(Float, nullable=True)  # $ total
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class StrategyFeeActual(Base):
    """Alpaca's actual fees for one strategy and trading day (ADR-0012), booked the
    next day by the fee reconciler from FEE account activities. The strategy's own
    session row keeps its same-day estimate untouched; the P&L views show
    ``realized + (estimated - actual)`` once ``status`` is complete or cutoff.

    ``actual`` is always recomputed from the stored ``fee_ids`` split (never added to),
    so a re-run, a restart or a row seen twice changes nothing."""

    __tablename__ = "strategy_fee_actuals"
    __table_args__ = (UniqueConstraint("strategy_key", "day", name="uq_strategy_fee_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_key: Mapped[str] = mapped_column(String(32), index=True)
    day: Mapped[date] = mapped_column(Date, index=True)          # trade (fee) date, ET
    estimated: Mapped[float] = mapped_column(Float, default=0.0)  # $ booked by the strategy
    actual: Mapped[float] = mapped_column(Float, default=0.0)     # $ from Alpaca FEE rows
    # {fee activity id: {"type": sub type, "amount": this strategy's share}}
    fee_ids: Mapped[dict] = mapped_column(JSON, default=dict)
    # pending (fee types still missing) | complete (all expected types) | cutoff
    status: Mapped[str] = mapped_column(String(12), default="pending")
    booked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class FundAllocation(Base):
    """Share of the live account equity given to one strategy, in percent."""

    __tablename__ = "fund_allocations"

    strategy_key: Mapped[str] = mapped_column(String(32), primary_key=True)
    percent: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )


class FundSnapshot(Base):
    """Account equity read once per New York session, with the split it was sized from."""

    __tablename__ = "fund_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_date: Mapped[date] = mapped_column(Date, unique=True)
    equity: Mapped[float] = mapped_column(Float)
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    allocations: Mapped[dict] = mapped_column(JSON, default=dict)
    source: Mapped[str] = mapped_column(String(16), default="on_demand")


class AppSession(Base):
    """An app login session (ADR-0023). Only the SHA-256 of the cookie's random id is
    stored; ``epoch`` ties it to the password it was made under (times: Unix seconds)."""

    __tablename__ = "app_sessions"

    id_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    epoch: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[float] = mapped_column(Float)
    last_seen: Mapped[float] = mapped_column(Float)


class StrategyCap(Base):
    """A strategy's live daily quantity cap, set from the dashboard (ADR-0025). No row:
    the environment's XSP_FLY_MAX_FLIES / QQQ_SPREAD_MAX_SPREADS, else 1. Paper ignores it."""

    __tablename__ = "strategy_caps"

    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    cap: Mapped[int] = mapped_column(BigInteger)     # no ceiling: up to a SQL BIGINT
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class SettingsAudit(Base):
    """One dashboard change to a live setting (ADR-0025), written in the same transaction
    as the change. ``session`` is a short prefix of the login session's stored hash
    (never the id); ``client`` the login's client key (ADR-0023)."""

    __tablename__ = "settings_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
    setting: Mapped[str] = mapped_column(String(64), index=True)
    old: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    new: Mapped[int] = mapped_column(BigInteger)
    fund_units: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    session: Mapped[str] = mapped_column(String(16), default="")
    client: Mapped[str] = mapped_column(String(64), default="")
    source: Mapped[str] = mapped_column(String(16), default="dashboard")


class PnlSample(Base):
    """One strategy's P&L at one minute (ADR-0028), for the chart's P&L line. Written
    only by the live service's sampler, from the same live_positions figures as
    Positions. Kept 365 days."""

    __tablename__ = "pnl_samples"
    __table_args__ = (UniqueConstraint("strategy_key", "t", name="uq_pnl_samples_key_t"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_key: Mapped[str] = mapped_column(String(32), index=True)
    session_date: Mapped[date] = mapped_column(Date, index=True)
    t: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)  # UTC minute
    open: Mapped[float | None] = mapped_column(Float, nullable=True)
    realized: Mapped[float | None] = mapped_column(Float, nullable=True)
    total: Mapped[float | None] = mapped_column(Float, nullable=True)
    approximate: Mapped[bool] = mapped_column(Boolean, default=False)
