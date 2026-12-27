"""Beijing-day submission counts inferred from successful leaderboard reads."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
import fcntl
from pathlib import Path

from ..config import parse_iso, read_json, read_jsonl, workspace_state_dir
from .judge_quota import beijing_date
from .judge_score_fetch import atomic_write_json


def observe(workspace: Path, scope: list[str], rows: list[dict], now: datetime) -> dict | None:
    """Keep the first and latest counters, never a history of full leaderboards."""
    occurrences = Counter(row["team"] for row in rows)
    counts = {r["team"]: r["submissions"] for r in rows
              if r["team"] and occurrences[r["team"]] == 1 and r["submissions"] >= 0}
    if not counts:
        return None
    path = workspace_state_dir(workspace) / "leaderboard-daily.json"
    day = beijing_date(now)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = read_json(path)
            if not (isinstance(state, dict) and state.get("scope") == scope
                    and all(isinstance(state.get(k), dict) for k in ("first", "latest", "previous"))
                    and isinstance(state.get("at"), (int, float)) and parse_iso(state.get("since"))):
                state = {}
            if state and state["at"] > now.timestamp():
                return None
            if state.get("day") != day:
                state = {"scope": scope, "day": day, "since": now.isoformat(),
                         "first": counts, "previous": state.get("latest", {})}
            state.update(at=now.timestamp(), latest=counts)
            atomic_write_json(path, state)
            return state
    except OSError:
        # Read-only workspaces must still be able to display the official board.
        return None


def _receipt_count(workspace: Path, now: datetime) -> int:
    """Deduplicate terminal outcomes and in-flight judge receipts by submission ID."""
    from .submit_reconcile import local_receipts

    receipts = local_receipts(workspace)
    for row in read_jsonl(workspace / "results" / "submit-queue-outcome.jsonl"):
        if not isinstance(row, dict) or row.get("status") in ("skipped", "duplicate", "rejected"):
            continue
        if row.get("submission_id"):
            receipts.setdefault(str(row["submission_id"]), row)
    day = beijing_date(now)
    stamps = (parse_iso(row.get("submitted_at")) for row in receipts.values())
    return sum(1 for stamp in stamps if stamp and stamp.tzinfo and stamp <= now and beijing_date(stamp) == day)


def annotate(workspace: Path, scope: list[str], rows: list[dict], mine: str, now: datetime) -> str | None:
    """Annotate measured rows in place, returning the start of the observation window."""
    state = observe(workspace, scope, rows, now)
    if not state:
        return None
    for row in rows:
        name = row["team"]
        first = state["first"].get(name)
        if name not in state["latest"] or not isinstance(first, int) or not 0 <= first <= row["submissions"]:
            continue
        # Equal counters on both sides of midnight establish the exact starting count.
        full = first == 0 or state["previous"].get(name) == first
        row["today"] = row["submissions"] - first
        row["today_kind"] = "full" if full else "observed"
        if name == mine and not full:
            try:
                local = _receipt_count(workspace, now)
            except (OSError, ValueError, AttributeError):
                continue
            # Receipts and observed increases overlap. Never add the two sources.
            if row["today"] < local <= row["submissions"]:
                row.update(today=local, today_kind="receipts")
    return state["since"]
