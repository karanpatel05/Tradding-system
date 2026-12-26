"""Publish the strategy comparison for the Backtests tab.

    cd backend && python -m scripts.publish_strategy_comparison SOURCE_FOLDER [--check]

SOURCE_FOLDER holds daily_pnl.json and strategies.json, and is only read. Both files are
validated first; then one snapshot replaces the old one in a single step under
<history cache>/strategy_comparison/snapshot.json. If anything is wrong, the old snapshot
stays and the exit code is 1. The app only ever reads the snapshot.

The history cache is --cache-dir, else HISTORY_CACHE_DIR, else backend/data_cache."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from app.services import strategy_comparison as sc

DEFAULT_CACHE = Path(__file__).resolve().parents[1] / "data_cache"


def _load(folder: Path, name: str):
    try:
        return json.loads((folder / name).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise sc.InvalidData(f"{name} can't be read ({type(exc).__name__})") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish the strategy comparison snapshot.")
    parser.add_argument("source", type=Path, help="folder with daily_pnl.json and strategies.json")
    parser.add_argument("--cache-dir", type=Path,
                        default=Path(os.environ.get("HISTORY_CACHE_DIR") or DEFAULT_CACHE))
    parser.add_argument("--check", action="store_true", help="validate and report; write nothing")
    args = parser.parse_args(argv)
    try:
        snapshot = sc.build_snapshot(_load(args.source, "daily_pnl.json"),
                                     _load(args.source, "strategies.json"))
    except sc.InvalidData as exc:
        print(f"Not published: {exc}. The previous snapshot is unchanged.", file=sys.stderr)
        return 1
    days = sum(len(rows) for rows in snapshot["daily"].values())
    print(f"{len(snapshot['strategies'])} strategies, {days:,} days, data through {snapshot['data_through']}")
    if args.check:
        print("Check only: nothing written.")
        return 0
    try:
        path = sc.write_snapshot(snapshot, args.cache_dir)
    except OSError as exc:
        print(f"Not published: can't write the snapshot ({type(exc).__name__}). "
              "The previous snapshot is unchanged.", file=sys.stderr)
        return 1
    print(f"Published {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
