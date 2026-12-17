"""Offline comparison of 30% target touches against 10% stops on archived M5 bars.

Each observation is a symbol-day. These are descriptive price paths without executable fills.
"""
import argparse
from datetime import date
import json
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from god_help_tradebot.reach_study import audit, audit_both


def _discovery_dates(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("roster"), list):
        data = data["roster"]
    if isinstance(data, dict):
        data = [{"symbol": symbol, "first_seen": stamp} for symbol, stamp in data.items()]
    if not isinstance(data, list):
        raise ValueError("Expected a JSON roster or symbol to date mapping")
    dates = {}
    for item in data:
        symbol = item["symbol"]
        stamp = date.fromisoformat(item["first_seen"]).isoformat()
        dates[symbol] = min(stamp, dates.get(symbol, stamp))
    return dates


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bars", nargs="?", type=Path, default=Path("research/webull/bars"))
    parser.add_argument("--start", type=date.fromisoformat, default=date.min)
    parser.add_argument("--end", type=date.fromisoformat, default=date.max)
    parser.add_argument("--side", choices=("long", "short", "both"), default="both")
    parser.add_argument("--supplemental", type=Path, help="Also include the Webull forward-bars directory")
    parser.add_argument("--backfill", type=Path, help="Also include the Webull backfill directory")
    parser.add_argument("--tracking", type=Path, help="Include the fixed-roster follow-up directory")
    parser.add_argument("--first-seen", type=Path, help="JSON roster or mapping of tickers to first observation dates")
    args = parser.parse_args()
    if args.end < args.start:
        parser.error("--end must be on or after --start")
    try:
        reports = audit_both(args.bars, args.start, args.end, supplemental=args.supplemental, backfill=args.backfill,
                             tracking=args.tracking, first_seen=_discovery_dates(args.first_seen) if args.first_seen else None)
        if args.side != "both":
            reports = {args.side: reports[args.side]}
        print(json.dumps(reports, indent=2, sort_keys=True, allow_nan=False))
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
