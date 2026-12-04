"""Rebuild AURUM's empirical calibration table from real Binance candles.

Usage (from the project root, with the virtualenv active):

    .\\.venv\\Scripts\\python.exe tools\\optimize.py --days 120

The script prints the top and bottom cells by net expectancy and writes
``data/calibration.json``.  The API loads that file on the next scan, so no
restart is required.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import calibration, config  # noqa: E402


def _fmt(row: dict, key: str) -> str:
    return (
        f"{key:34s} n={row['n']:4d}  win={row['win_rate']:5.1f}%  "
        f"tp1={row['tp1_rate']:5.1f}%  tp2={row['tp2_rate']:5.1f}%  "
        f"net={row['net_expectancy_r']:+.3f}R  low={row['edge_low_r']:+.3f}R"
    )


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=120, help="history window in days")
    parser.add_argument("--fee-bps", type=float, default=5.0)
    parser.add_argument("--slip-bps", type=float, default=2.0)
    parser.add_argument("--dry-run", action="store_true", help="do not write the JSON file")
    args = parser.parse_args()

    window = max(30, min(args.days, 120))
    print(f"Fetching {window} days of {', '.join(config.SYMBOLS)} candles from Binance...")
    payload = await calibration.build(
        window_days=window,
        fee_bps=args.fee_bps,
        slip_bps=args.slip_bps,
    )
    print(
        f"Replayed {payload['replay_trades']} signals across "
        f"{sum(payload['bars'].values())} candles in {payload['elapsed_sec']}s"
    )

    cells = list(payload["cells"].items())
    cells.sort(key=lambda kv: kv[1]["net_expectancy_r"], reverse=True)
    print("\nStrongest calibrated cells (net of costs):")
    for key, row in cells[:12]:
        print("  " + _fmt(row, key))
    print("\nWeakest calibrated cells:")
    for key, row in cells[-12:]:
        print("  " + _fmt(row, key))

    positive = sum(1 for _, row in cells if row["net_expectancy_r"] > 0)
    blocked = sum(1 for _, row in cells if calibration.blocks(row))
    print(
        f"\n{len(cells)} cells kept (n >= {calibration.MIN_SAMPLES}); "
        f"{positive} have positive net expectancy; {blocked} would be vetoed."
    )

    if args.dry_run:
        print("Dry run: calibration file not written.")
        return 0
    path = calibration.save(payload)
    print(f"Wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
