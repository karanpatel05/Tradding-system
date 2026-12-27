"""One-time re-pricing of stored QQQ backtest rows with the FINRA TAF (real fees).

User decision 2026-12-08 ("backtest data will show real commission"; the PM decided the
whole history is re-priced, not only new days): QQQ's backtest now includes the FINRA
trading activity fee Alpaca actually charges ($0.00279 per sold contract,
``alpaca_option_costs.TAF_PER_CONTRACT_SOLD``). Each stored row is one 1-lot spread with
two sales (the opening short and the closing long), and every fee type is rounded up on
its own daily total, so the TAF adds exactly ``taf_delta()`` ($0.01) to each traded
day's fees, whatever its proceeds: the same figure ``option_costs(finra_taf=True)`` adds.

A marker file next to the CSV records that it was migrated, so it is applied once:
  * the refresh (``refresh_qqq_backtest``) migrates the published CSV under its lock,
    before it seeds from the bundled snapshot;
  * the bundled snapshot in the repo was migrated with this CLI and carries its marker:
      python -m scripts.qqq_fee_migration app/data/backtests/qqq_credit_spread/daily_alpaca_zero_spread.csv
XSP and SPY rows are never touched.
"""
from __future__ import annotations

import argparse
from decimal import Decimal
from pathlib import Path

import scripts._unused_db  # noqa: F401  (first: the app imports below load app.db)
from app.services import qqq_backtest_report as report
from app.services.alpaca_option_costs import option_costs
from scripts.daily_backtest import load_rows, publish_rows

MARKER = ".fees-finra-taf"


def taf_delta() -> Decimal:
    """What the TAF adds to one 1-lot QQQ spread day (two sold contracts)."""
    with_taf = option_costs(buys=2, sells=2, sell_premium_usd=0, finra_taf=True)[1]
    without = option_costs(buys=2, sells=2, sell_premium_usd=0)[1]
    return with_taf - without


def add_taf(rows: dict) -> int:
    """Add the TAF to every traded row's fees (and net P&L). Returns rows changed."""
    delta, n = taf_delta(), 0
    for row in rows.values():
        if row.get("status") != "traded" or not row.get("fees_usd"):
            continue
        fees = Decimal(row["fees_usd"]) + delta
        gross = Decimal(row["gross_pnl_usd"])
        commission = Decimal(row.get("commissions_usd") or "0")
        row["fees_usd"] = f"{fees:.2f}"
        row["net_pnl_usd"] = f"{gross - commission - fees:.2f}"
        n += 1
    return n


def marker_path(csv_path: Path) -> Path:
    return csv_path.parent / MARKER


def migrate(csv_path: Path) -> int | None:
    """Migrate ``csv_path`` once. None when already migrated (its marker exists); else
    the number of rows changed (0 for no file: the marker still records the fee basis,
    so rows priced from now on, which already include the TAF, are never re-priced)."""
    marker = marker_path(csv_path)
    if marker.exists():
        return None
    n = 0
    if csv_path.exists():
        rows = load_rows(csv_path, report)
        n = add_taf(rows)
        if n:
            publish_rows(csv_path, rows, report)
    marker.write_text(f"FINRA TAF added to {n} traded rows ({taf_delta()} each)\n",
                      encoding="utf-8")
    return n


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("csv", type=Path, help="a QQQ daily backtest CSV")
    a = ap.parse_args()
    n = migrate(a.csv)
    print("already migrated" if n is None else f"{n} traded rows re-priced with the TAF")


if __name__ == "__main__":
    main()
