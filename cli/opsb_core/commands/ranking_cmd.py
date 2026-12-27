"""Read-only leaderboard for the dedicated macOS view and terminal."""
import json
import sys
from datetime import datetime, timedelta, timezone

from ..config import ConfigRepository
from ..services.ranking_service import contest_leaderboard


def run_ranking(args) -> int:
    workspace = ConfigRepository.resolve_workspace(args.workspace, ConfigRepository.load())
    try:
        board = contest_leaderboard(workspace, force=args.refresh)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"Leaderboard unavailable ({type(exc).__name__})", file=sys.stderr)
        return 1
    if args.json:
        # Include counts, never captain identifiers, receipt IDs or local roster data.
        keys = ("contest_id", "fetched_at", "stale", "rows", "today_since")
        print(json.dumps({k: board[k] for k in keys if k in board}, ensure_ascii=False))
    else:
        print(board["fetched_at"], "(cached, offline)" if board["stale"] else "")
        if board.get("today_since"):
            start = datetime.fromisoformat(board["today_since"]).astimezone(timezone(timedelta(hours=8)))
            print("Today (UTC+8): + observed since", start.strftime("%H:%M:%S"), "· ≥ local receipts")
        print("Rank\tScore\tPassed\tTried\tSubmissions\tToday\tTeam")
        for row in board["rows"]:
            prefix = {"receipts": "≥", "observed": "+"}.get(row.get("today_kind"), "")
            daily = prefix + str(row.get("today", "—"))
            print("{rank}\t{score:.2f}\t{passed}\t{attempts}\t{submissions}\t{daily}\t{team}".format(**row, daily=daily))
    return 0
