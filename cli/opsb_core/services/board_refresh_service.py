"""24h Auto-Drift Refresh: live `tbest(t)`, frontier, board scores & Simplex MAP recalibration.

In multi-day KernelC contests, site-wide `tbest_i(t)` tightens monotonically as rival
teams submit faster kernels.  If an agent or `OpsSupervisor.app` starts >24h after the
last submission (or >24h after the last board refresh), cached `tbest`, frontier Top1/Top5,
live scores (`gamma_p`), and `calibration.json` predictions go stale.

This service performs a lightweight read-only refresh (`GET /api/problems/{pid}/ranking`)
across all contest problems (~2s total, zero rate-limit cost), persists
`results/scoring-evidence/live-board-tbest.json`, refreshes `results/score-snapshot.json`,
and re-runs `BenchmarkCalibrator` so predicted scores, `gamma_p`, and bucket headroom
stay anchored to live `tbest(t)`.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from .judge_score_fetch import (
    TERMINAL_JUDGE_STATUSES,
    _page_score_range,
    fetch_json_with_cookie,
)
from typing import Any, Callable

from ..config import SUPERVISOR_ROOT, invalidate_ttl_cache, parse_iso, read_json, read_jsonl, resolve_python_exe, utc_now
from ..device_env import device_text

DEFAULT_STALE_HOURS = 24.0
DEFAULT_SCORE_DRIFT_PTS = 0.5
ATTEMPT_THROTTLE_SEC = 300.0
REQUEST_TIMEOUT_SEC = 10.0
RANK_TIER_CUTOFFS = (1, 3, 5, 10, 30, 50)


def extract_frontier_tiers(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract sorted rank-tier cutoff scores (Top 1/3/5/10/30/50) from ranking page-1 rows."""
    tiers: list[dict[str, Any]] = []
    for rank_k in RANK_TIER_CUTOFFS:
        if rank_k <= len(rows) and isinstance(rows[rank_k - 1], dict):
            raw_sc = rows[rank_k - 1].get("score")
            if isinstance(raw_sc, (int, float)) and not isinstance(raw_sc, bool):
                tiers.append({"rank": rank_k, "score": round(float(raw_sc), 2)})
    return tiers


def extract_frontier_scores(rows: list[dict[str, Any]], limit: int = 100) -> list[float]:
    """Extract ordered top-N leaderboard scores (rank 1..N) for accurate rank lookup."""
    scores: list[float] = []
    for row in rows[:limit]:
        if isinstance(row, dict):
            raw_sc = row.get("score")
            if isinstance(raw_sc, (int, float)) and not isinstance(raw_sc, bool):
                scores.append(round(float(raw_sc), 2))
    return scores


def estimate_rank_for_score(
    score: float,
    *,
    frontier_scores: list[float] | None = None,
    rank_tiers: list[dict[str, Any]] | None = None,
    total_teams: int | None = None,
    our_score: float | None = None,
    our_rank: int | None = None,
) -> int | None:
    """Estimate leaderboard rank for `score` from top-N leaderboard scores / rank-tier cutoffs."""
    if not isinstance(score, (int, float)) or isinstance(score, bool) or score <= 0.0:
        return None
    target = float(score)
    total = int(total_teams) if isinstance(total_teams, int) and total_teams > 0 else None

    # 1. Exact insertion rank inside cached top-N leaderboard rows (e.g. top 100 from page 1)
    clean_scores = [
        float(s) for s in (frontier_scores or [])
        if isinstance(s, (int, float)) and not isinstance(s, bool)
    ]
    if clean_scores:
        if target + 0.005 >= clean_scores[-1]:
            higher = sum(1 for s in clean_scores if s > target + 0.005)
            return higher + 1
        # Below top-N: if target matches our live board score, use our exact live rank
        if (isinstance(our_rank, int) and our_rank > 0
                and isinstance(our_score, (int, float)) and abs(target - float(our_score)) <= 0.05):
            return our_rank

    # 2. Piecewise-linear interpolation across known (rank, score) anchors
    anchors: dict[int, float] = {}
    if clean_scores:
        anchors[1] = clean_scores[0]
        anchors[len(clean_scores)] = clean_scores[-1]
    for tier in (rank_tiers or []):
        if isinstance(tier, dict) and isinstance(tier.get("rank"), int) and isinstance(tier.get("score"), (int, float)):
            rk = int(tier["rank"])
            if rk > 0:
                anchors.setdefault(rk, float(tier["score"]))
    if isinstance(our_rank, int) and our_rank > 0 and isinstance(our_score, (int, float)) and float(our_score) > 0:
        anchors.setdefault(our_rank, float(our_score))
    if not anchors:
        return None

    pts = sorted(anchors.items(), key=lambda kv: kv[0])
    # Match or beat best known rank
    if target + 0.005 >= pts[0][1]:
        return pts[0][0]
    for (r1, s1), (r2, s2) in zip(pts, pts[1:]):
        if target + 0.005 >= s2:
            if s1 <= s2:
                return r2
            frac = max(0.0, min(1.0, (s1 - target) / (s1 - s2)))
            return max(r1, min(r2, int(round(r1 + frac * (r2 - r1)))))

    # Below lowest anchor: extrapolate toward total_teams (score -> 0)
    last_r, last_s = pts[-1]
    if total and total > last_r and last_s > 0:
        frac = max(0.0, min(1.0, (last_s - target) / last_s))
        est = int(round(last_r + frac * (total - last_r)))
        return max(last_r + 1, min(total, est))
    return last_r + 1

_bg_lock = threading.Lock()
_bg_running: set[Path] = set()


def live_board_path(workspace: Path) -> Path:
    return workspace / "results" / "scoring-evidence" / "live-board-tbest.json"


def decay_anchors_path(workspace: Path) -> Path:
    return workspace / "results" / "scoring-evidence" / "board-decay-anchors.json"


def _record_decay_anchors(workspace: Path, updated_problems: dict[str, Any], now_iso: str) -> None:
    """Persist empirical live-board decay ratios (`live_score / judged_score`) before newer submits overwrite them."""
    outcomes = read_jsonl(workspace / "results" / "submit-queue-outcome.jsonl")
    if not outcomes:
        return
    judged_by_sid: dict[str, tuple[str, str, str, float]] = {}
    for row in outcomes:
        sid = str(row.get("submission_id") or "").strip()
        if not sid or str(row.get("status") or "") not in ("Pass", "Accepted"):
            continue
        sc = row.get("score")
        if not isinstance(sc, (int, float)) or isinstance(sc, bool) or float(sc) <= 0.0:
            sc = row.get("official_score")
        if not isinstance(sc, (int, float)) or isinstance(sc, bool) or float(sc) <= 0.0:
            continue
        ts = str(row.get("submitted_at") or row.get("finished_at") or "").strip()
        if not ts:
            continue
        judged_by_sid.setdefault(
            sid,
            (str(row.get("title") or ""), str(row.get("canonical_sha") or row.get("sha") or ""), ts, float(sc)),
        )
    if not judged_by_sid:
        return

    ap = decay_anchors_path(workspace)
    existing = read_json(ap, {})
    problems_map: dict[str, list[dict[str, Any]]] = {}
    if isinstance(existing, dict) and isinstance(existing.get("problems"), dict):
        for k, v in existing["problems"].items():
            if isinstance(v, list):
                problems_map[str(k)] = [item for item in v if isinstance(item, dict)]

    changed = False
    for title, pdata in updated_problems.items():
        if not isinstance(pdata, dict):
            continue
        sid = str(pdata.get("board_submission_id") or "").strip()
        obs_raw = pdata.get("our_score")
        if not sid or sid not in judged_by_sid:
            continue
        if not isinstance(obs_raw, (int, float)) or isinstance(obs_raw, bool) or float(obs_raw) <= 0.0:
            continue
        j_title, sha, judged_at, judged_sc = judged_by_sid[sid]
        if j_title and j_title != title:
            continue
        obs_sc = round(float(obs_raw), 2)
        if obs_sc >= judged_sc - 0.05:
            continue
        gamma = round(max(0.5, min(1.0, obs_sc / judged_sc)), 4)
        if not (0.5 <= gamma < 1.0):
            continue
        entry = {
            "submission_id": sid,
            "sha": sha,
            "judged_at": judged_at,
            "judged_score": round(judged_sc, 2),
            "observed_at": now_iso,
            "observed_score": obs_sc,
            "gamma": gamma,
            "tbest": list((pdata.get("tbest") or [])[:5]),
        }
        cur_list = problems_map.setdefault(title, [])
        replaced = False
        for idx, prev in enumerate(cur_list):
            if str(prev.get("submission_id") or "") == sid:
                if prev != entry:
                    cur_list[idx] = entry
                    changed = True
                replaced = True
                break
        if not replaced:
            cur_list.append(entry)
            cur_list.sort(key=lambda item: str(item.get("observed_at") or ""))
            if len(cur_list) > 20:
                del cur_list[:-20]
            changed = True

    if changed:
        _atomic_write_json(ap, {"schema_version": 1, "updated_at": now_iso, "problems": problems_map})


def _lock_path(workspace: Path) -> Path:
    return workspace / "results" / "scoring-evidence" / ".board-refresh.lock"


def _session_info() -> tuple[str, str, str]:
    """Return (base_url, cookie_header, user_id) from `~/.parhelion/sessions/` or `~/.judge/session.json`."""
    parhelion_home = Path(os.environ.get("PARHELION_HOME") or os.environ.get("OPSB_HOME") or (Path.home() / ".parhelion")).expanduser()
    candidates = [
        os.environ.get("JUDGE_SESSION_FILE"),
        str(parhelion_home / "sessions" / "primary.json"),
        str(Path.home() / ".judge" / "session.json"),
    ]
    path = next((Path(c).expanduser() for c in candidates if c and Path(c).expanduser().is_file()), Path.home() / ".judge" / "session.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    base = str(data.get("base_url") or device_text("judge_base")).rstrip("/")
    user_id = str(data.get("user_id") or "")
    jar = []
    for rec in data.get("cookies") or []:
        name = rec.get("name")
        value = rec.get("value")
        if name and value is not None:
            jar.append(f"{name}={value}")
    return base, "; ".join(jar), user_id


def _all_team_sessions() -> list[tuple[str, str, str]]:
    """Return all connected teammate sessions (base_url, cookie_header, user_id)."""
    out: list[tuple[str, str, str]] = []
    seen_uids: set[str] = set()
    parhelion_home = Path(os.environ.get("PARHELION_HOME") or os.environ.get("OPSB_HOME") or (Path.home() / ".parhelion")).expanduser()
    candidates: list[Path] = []
    env_p = os.environ.get("JUDGE_SESSION_FILE")
    if env_p:
        candidates.append(Path(env_p))
    candidates.append(parhelion_home / "sessions" / "primary.json")
    if (parhelion_home / "sessions").is_dir():
        candidates.extend(sorted((parhelion_home / "sessions").glob("*.json")))
    candidates.append(Path.home() / ".judge" / "session.json")
    sdir = Path.home() / ".judge" / "sessions"
    if sdir.is_dir():
        candidates.extend(sorted(sdir.glob("*.json")))
    for p in candidates:
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        base = str(data.get("base_url") or device_text("judge_base")).rstrip("/")
        uid = str(data.get("user_id") or "")
        jar = "; ".join(
            f"{rec['name']}={rec['value']}"
            for rec in (data.get("cookies") or [])
            if rec.get("name") and rec.get("value") is not None
        )
        if jar and (not uid or uid not in seen_uids):
            if uid:
                seen_uids.add(uid)
            out.append((base, jar, uid))
    return out


def _get_json(base: str, cookie: str, path: str) -> Any:
    return fetch_json_with_cookie(base, cookie, path, timeout=REQUEST_TIMEOUT_SEC)


def _latest_submit_epoch(workspace: Path) -> float:
    results_dir = workspace / "results"
    latest = 0.0
    if not results_dir.is_dir():
        return latest
    for rf in results_dir.glob("*/*/submission-receipt.json"):
        rd = read_json(rf, {})
        if isinstance(rd, dict):
            dt = parse_iso(rd.get("submitted_at"))
            if dt:
                latest = max(latest, dt.timestamp())
    for o in read_jsonl(results_dir / "submit-queue-outcome.jsonl"):
        if o.get("status") not in ("rejected", "skipped", "duplicate") and o.get("submission_id"):
            dt = parse_iso(o.get("submitted_at") or o.get("finished_at"))
            if dt:
                latest = max(latest, dt.timestamp())
    return latest


def _resolve_team_name(workspace: Path) -> str:
    from . import ranking_service
    from .contest_service import resolve_workspace_meta

    ranking = ranking_service.team_ranking(workspace, allow_fetch=False) or {}
    target = ranking_service._target(workspace)
    if target and len(target) > 3:
        return ranking.get("team_name") or ""
    return ranking.get("team_name") or resolve_workspace_meta(workspace).get("team_name") or ""


def board_scope(workspace: Path) -> dict:
    from . import ranking_service

    target = ranking_service._target(workspace)
    if not target or len(target) == 3:
        return {}
    ranking = ranking_service._read_cache(ranking_service._cache_path(workspace), target) or {}
    return {"target": list(target), "team_id": ranking.get("team_id"), "team_name": ranking.get("team_name")}


def current_board(workspace: Path, problems: dict) -> tuple[dict, dict, dict]:
    """One captain-scoped snapshot for the scheduler and the contest inspector."""
    scope = board_scope(workspace)
    payload = read_json(live_board_path(workspace), {}) or {}
    snapshot = {} if scope else read_json(workspace / "results/score-snapshot.json", {}) or {}
    payload_scope = payload.get("scope", {})
    scope_matches = payload_scope == scope
    if (scope and not scope_matches and isinstance(payload_scope, dict)
            and payload_scope.get("target") == scope.get("target")):
        team_fields = ("team_id", "team_name")
        # The captain target is stable while the ranking cache is temporarily unavailable.
        scope_matches = (
            any(scope.get(field) is None and payload_scope.get(field) for field in team_fields)
            and all(scope.get(field) is None or scope[field] == payload_scope.get(field) for field in team_fields)
        )
    live = payload.get("problems", {}) if scope_matches else {}
    matched = {}
    for title, meta in problems.items():
        row = live.get(title) or {}
        if row.get("problem_id") and row["problem_id"] != meta.get("problem_id"):
            continue
        if not isinstance(row.get("listed"), bool):
            continue
        matched[title] = row
        score = row.get("our_score")
        status = "unranked" if not row["listed"] else (
            "board-unknown" if score is None else row.get("our_status") or ("Pass" if score > 0 else "ranked")
        )
        snapshot[title] = {"listed": row["listed"], "score": score, "status": status,
                           "rank": row.get("our_rank"), "submission_id": row.get("board_submission_id"),
                           "public_times_us": row.get("our_public_times_us") or []}
    return snapshot, matched, scope


def inspect_board_freshness(
    workspace: Path,
    max_age_hours: float = DEFAULT_STALE_HOURS,
    *,
    score_drift: float | None = None,
    drift_threshold: float = DEFAULT_SCORE_DRIFT_PTS,
) -> dict[str, Any]:
    now_ep = utc_now().timestamp()
    bp = live_board_path(workspace)
    data = read_json(bp, {}) if bp.is_file() else {}
    scope = board_scope(workspace)
    if data.get("scope", {}) != scope:
        data = {}
    fetched_dt = parse_iso(data.get("fetched_at")) if isinstance(data, dict) else None
    attempt_dt = parse_iso(data.get("attempt_at")) if isinstance(data, dict) else None
    last_sub_ep = _latest_submit_epoch(workspace)

    refresh_age_hrs = round((now_ep - fetched_dt.timestamp()) / 3600.0, 2) if fetched_dt else None
    submit_age_hrs = round((now_ep - last_sub_ep) / 3600.0, 2) if last_sub_ep > 0 else None
    attempt_age_sec = (now_ep - attempt_dt.timestamp()) if attempt_dt else float("inf")
    terminal_epoch = max((stamp.timestamp()
        for row in read_jsonl(workspace / "results" / "submit-queue-outcome.jsonl")
        if row.get("submission_id") and row.get("status") in TERMINAL_JUDGE_STATUSES
        if (stamp := parse_iso(row.get("finished_at") or row.get("reconciled_at")))), default=0.0)

    stale = False
    reason = "fresh"
    if fetched_dt is None:
        stale = True
        reason = "never_refreshed"
    elif terminal_epoch > fetched_dt.timestamp():
        stale = True
        reason = "judge_result"
    elif score_drift is not None and abs(float(score_drift)) >= float(drift_threshold):
        stale = True
        reason = f"score_drift={abs(float(score_drift)):.2f}pts"
    elif refresh_age_hrs is not None and refresh_age_hrs >= max_age_hours:
        stale = True
        reason = f"refresh_age={refresh_age_hrs:.1f}h>={max_age_hours:.0f}h"
    elif (
        last_sub_ep > 0
        and submit_age_hrs is not None
        and submit_age_hrs >= max_age_hours
        and fetched_dt.timestamp() < last_sub_ep + max_age_hours * 3600.0
    ):
        stale = True
        reason = f"submit_gap={submit_age_hrs:.1f}h>={max_age_hours:.0f}h"

    new_receipt = terminal_epoch > (attempt_dt.timestamp() if attempt_dt else 0.0)
    throttled = stale and not new_receipt and (attempt_age_sec < ATTEMPT_THROTTLE_SEC)
    return {
        "stale": stale,
        "should_refresh": stale and not throttled and (not scope or bool(scope["team_name"])),
        "throttled": throttled,
        "reason": reason,
        "last_refreshed_at": data.get("fetched_at") if isinstance(data, dict) else None,
        "refresh_age_hours": refresh_age_hrs,
        "hours_since_last_submit": submit_age_hrs,
        "max_age_hours": max_age_hours,
    }


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def refresh_board_and_recalibrate(
    workspace: Path,
    *,
    force: bool = False,
    max_age_hours: float = DEFAULT_STALE_HOURS,
    recalibrate: bool = True,
    score_drift: float | None = None,
) -> dict[str, Any]:
    """Fetch live tbest / frontier / board scores for all 10 problems and recalibrate models."""
    fresh = inspect_board_freshness(workspace, max_age_hours=max_age_hours, score_drift=score_drift)
    if not force and not fresh["should_refresh"]:
        return {"ok": True, "skipped": True, **fresh}

    lock_f = _lock_path(workspace)
    lock_f.parent.mkdir(parents=True, exist_ok=True)
    with lock_f.open("a") as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": True, "skipped": True, "reason": "refresh_in_progress", **fresh}

        try:
            # Re-check after lock acquisition
            fresh2 = inspect_board_freshness(workspace, max_age_hours=max_age_hours, score_drift=score_drift)
            if not force and not fresh2["should_refresh"]:
                return {"ok": True, "skipped": True, **fresh2}

            bp = live_board_path(workspace)
            scope = board_scope(workspace)
            if scope and not scope["team_name"]:
                return {"ok": False, "error": "Awaiting captain team registration"}
            prev_payload_raw = read_json(bp, {}) if bp.is_file() else {}
            scope_changed = bool(scope and prev_payload_raw.get("scope", {}) != scope)
            prev_payload = {"scope": scope} if prev_payload_raw.get("scope", {}) != scope else prev_payload_raw
            prev_boards = prev_payload.get("problems", {}) if isinstance(prev_payload, dict) else {}

            # Mark attempt timestamp immediately so failures don't hot-loop
            now_iso = datetime.now(timezone.utc).isoformat()
            if isinstance(prev_payload, dict):
                prev_payload["attempt_at"] = now_iso
                try:
                    _atomic_write_json(bp, prev_payload)
                except Exception:
                    pass

            from . import ranking_service
            if scope:
                base, cookie = ranking_service.captain_session(tuple(scope["target"]))
                user_id = scope["target"][4]
                team_sessions = [(base, cookie, user_id)]
            else:
                base, cookie, user_id = _session_info()
                team_sessions = _all_team_sessions() or [(base, cookie, user_id)]
            team_user_ids = {uid for _, _, uid in team_sessions if uid}
            if user_id:
                team_user_ids.add(user_id)
            team_name = _resolve_team_name(workspace)
            from .contest_service import resolve_workspace_meta
            problems = resolve_workspace_meta(workspace)["problems"]
            if not isinstance(problems, list) or not problems:
                return {"ok": False, "error": f"no contest problems under {workspace}"}

            snap_path = workspace / "results" / "score-snapshot.json"
            snap = {} if scope_changed else (read_json(snap_path, {}) if snap_path.is_file() else {})
            if not isinstance(snap, dict):
                snap = {}
            snap_updates: dict[str, dict[str, Any]] = {}

            updated_problems: dict[str, Any] = {}
            drift_alerts: list[dict[str, Any]] = []

            for p in problems:
                title = p.get("title")
                pid = p.get("problem_id")
                if not title or not pid:
                    continue

                tbest_list: list[float] = []
                total_cases = None
                frontier_top1: float | None = None
                frontier_top5: float | None = None
                frontier_tiers: list[dict[str, Any]] = []
                frontier_scores: list[float] = []
                our_row: dict[str, Any] | None = None
                tc_ids: list[str] = []

                prev_entry = prev_boards.get(title) or {}
                prev_snap_for_hint = snap.get(title) if isinstance(snap.get(title), dict) else {}

                def _match_our_row(rows: list[Any]) -> dict[str, Any] | None:
                    best: dict[str, Any] | None = None
                    for r in rows:
                        if not isinstance(r, dict):
                            continue
                        r_uid = str(r.get("user_id") or "").strip()
                        r_tname = str(
                            r.get("team_name")
                            or ((r.get("team") or {}).get("team_name") if isinstance(r.get("team"), dict) else "")
                            or ""
                        ).strip()
                        is_team_row = (bool(team_user_ids) and bool(r_uid) and r_uid in team_user_ids) or (
                            bool(team_name) and bool(r_tname) and r_tname == team_name
                        )
                        if scope:
                            is_team_row = ranking_service.matches_team(r, scope["team_id"], scope["team_name"])
                        if is_team_row:
                            if best is None or float(r.get("score") or 0.0) > float(best.get("score") or 0.0):
                                best = r
                    return best

                d1 = _get_json(base, cookie, f"/api/problems/{pid}/ranking?page=1&size=100")
                if not isinstance(d1.get("rows"), list) or "pages" not in d1:
                    raise ValueError(f"Incomplete ranking response for {title}")
                ranking_total = d1.get("total")
                total_pages = max(1, int(d1.get("pages") or 1))
                total_cases = int(d1["total_testcase_count"]) if d1.get("total_testcase_count") else None
                tcs = d1.get("testcases") or []
                tbest_list = [float(x["tbest"]) for x in tcs if x.get("tbest") is not None]
                tc_ids = [str(x.get("id") or x.get("_id") or "") for x in tcs if x.get("tbest") is not None]
                rows1 = d1.get("rows") or []
                if rows1:
                    frontier_top1 = round(float(rows1[0].get("score") or 0.0), 2)
                    frontier_top5 = round(float(rows1[min(4, len(rows1) - 1)].get("score") or 0.0), 2)
                    frontier_tiers = extract_frontier_tiers(rows1)
                    frontier_scores = extract_frontier_scores(rows1, limit=100)
                our_row = _match_our_row(rows1)

                if our_row is None and total_pages > 1:
                    if not rows1:
                        raise ValueError(f"Missing ranking page 1 for {title}")
                    visited_pages: set[int] = {1}

                    def _load_page(pg: int) -> list[Any]:
                        nonlocal our_row
                        visited_pages.add(pg)
                        dp = _get_json(base, cookie, f"/api/problems/{pid}/ranking?page={pg}&size=100")
                        if not isinstance(dp.get("rows"), list) or "pages" not in dp:
                            raise ValueError(f"Incomplete ranking response for {title}")
                        r_list = dp.get("rows") or []
                        if not r_list and pg < total_pages:
                            raise ValueError(f"Missing ranking page {pg} for {title}")
                        cand = _match_our_row(r_list)
                        if cand is not None and (our_row is None or float(cand.get("score") or 0.0) > float(our_row.get("score") or 0.0)):
                            our_row = cand
                        return r_list

                    # In team-scoped contests each team has a single row: use score/rank hint to jump directly.
                    raw_hint = prev_snap_for_hint.get("score")
                    if not isinstance(raw_hint, (int, float)) or isinstance(raw_hint, bool) or float(raw_hint) <= 0.0:
                        raw_hint = prev_entry.get("our_score")
                    score_hint = (
                        float(raw_hint)
                        if isinstance(raw_hint, (int, float)) and not isinstance(raw_hint, bool) and float(raw_hint) > 0.0
                        else None
                    )
                    rank_hint_raw = prev_snap_for_hint.get("rank") or prev_entry.get("our_rank")
                    rank_hint = int(rank_hint_raw) if isinstance(rank_hint_raw, int) and rank_hint_raw > 100 else None

                    if scope and total_pages >= 3 and (score_hint is not None or rank_hint is not None):
                        anchor_page: int | None = None
                        if score_hint is not None:
                            lo, hi = 2, total_pages
                            _, p1_bot = _page_score_range(rows1)
                            hi_sc, lo_sc = p1_bot, 0.0
                            while lo <= hi and our_row is None:
                                if hi_sc is not None and hi_sc > lo_sc:
                                    frac = max(0.0, min(1.0, (hi_sc - score_hint) / (hi_sc - lo_sc)))
                                    guess = lo + int(round(frac * (hi - lo)))
                                else:
                                    guess = (lo + hi) // 2
                                guess = max(lo, min(hi, guess))
                                if guess in visited_pages:
                                    anchor_page = guess
                                    break
                                r_list = _load_page(guess)
                                if our_row is not None:
                                    break
                                pg_top, pg_bot = _page_score_range(r_list)
                                if pg_top is not None and score_hint > pg_top + 1e-6:
                                    hi = guess - 1
                                    lo_sc = pg_top
                                elif pg_bot is not None and score_hint < pg_bot - 1e-6:
                                    lo = guess + 1
                                    hi_sc = pg_bot
                                else:
                                    anchor_page = guess
                                    break
                            center = anchor_page if anchor_page is not None else max(2, min(total_pages, lo))
                        else:
                            center = max(2, min(total_pages, (rank_hint - 1) // 100 + 1))  # type: ignore[operator]
                        if our_row is None:
                            max_dist = max(center - 2, total_pages - center)
                            for dist in range(0, max_dist + 1):
                                cands = (center,) if dist == 0 else (center + dist, center - dist)
                                for cand_pg in cands:
                                    if 2 <= cand_pg <= total_pages and cand_pg not in visited_pages:
                                        _load_page(cand_pg)
                                        if our_row is not None:
                                            break
                                if our_row is not None:
                                    break
                    else:
                        for pg in range(2, total_pages + 1):
                            _load_page(pg)
                            if our_row is not None:
                                break

                prev_tbest = prev_entry.get("tbest") or []
                tbest_delta_pct = None
                if tbest_list and len(tbest_list) == len(prev_tbest) and sum(prev_tbest) > 0:
                    tbest_delta_pct = round(((sum(tbest_list) - sum(prev_tbest)) / sum(prev_tbest)) * 100.0, 2)

                our_times: list[float] = []
                if our_row is not None:
                    res_list = our_row.get("result") or []
                    if res_list and isinstance(res_list[0], dict):
                        id_set = set(tc_ids)
                        our_times = [
                            float(x["time"])
                            for x in res_list
                            if (not id_set or str(x.get("testcase_id") or "") in id_set) and x.get("time") is not None
                        ]
                    elif isinstance(our_row.get("times"), list):
                        our_times = [float(x) for x in our_row["times"] if x is not None]
                    # Fallback: query /api/submissions/{sid} using whichever teammate session owns it
                    sub_id = str(our_row.get("submission_id") or "")
                    if not our_times and sub_id:
                        for s_base, s_cookie, _ in team_sessions:
                            try:
                                sd = _get_json(s_base, s_cookie, f"/api/submissions/{sub_id}")
                                s_body = sd.get("data") if isinstance(sd, dict) and isinstance(sd.get("data"), dict) else sd
                                s_res = s_body.get("result") or [] if isinstance(s_body, dict) else []
                                times_from_sub = [float(x["time"]) for x in s_res if isinstance(x, dict) and x.get("time") is not None]
                                if times_from_sub:
                                    our_times = times_from_sub
                                    if not tbest_list:
                                        tbest_list = [float(x["best_time"]) for x in s_res if isinstance(x, dict) and x.get("best_time") is not None]
                                    break
                            except Exception:
                                continue

                    prev_snap = snap.get(title) if isinstance(snap.get(title), dict) else {}
                    prev_score = prev_snap.get("score")
                    raw_row_score = our_row.get("score")
                    has_pos_score = (
                        isinstance(raw_row_score, (int, float))
                        and not isinstance(raw_row_score, bool)
                        and float(raw_row_score) > 0.0
                    )
                    # Ranking rows may omit `"status"`; a positive ranking score is always a live Pass.
                    live_status = str(our_row.get("status") or ("Pass" if has_pos_score else (prev_snap.get("status") or "")))
                    live_score = round(float(raw_row_score or 0.0), 2) if live_status == "Pass" else 0.0
                    live_sid = our_row.get("submission_id") or prev_snap.get("submission_id")
                    snap_entry = {
                        **prev_snap,
                        "listed": True,
                        "rank": our_row.get("rank"),
                        "status": live_status,
                        "submission_id": live_sid,
                        "board_submission_id": live_sid,
                        "score": live_score,
                        "live_score": live_score,
                        "public_times_us": our_times if our_times else prev_snap.get("public_times_us", []),
                        "board_refreshed_at": now_iso,
                        **({"leader_score": frontier_top1} if frontier_top1 is not None else {}),
                    }
                    snap[title] = snap_entry
                    snap_updates[title] = snap_entry
                    if isinstance(prev_score, (int, float)) and abs(live_score - float(prev_score)) >= 0.05:
                        drift_alerts.append({
                            "title": title,
                            "score_before": round(float(prev_score), 2),
                            "score_after": live_score,
                            "delta": round(live_score - float(prev_score), 2),
                        })
                elif scope:
                    snap_entry = {
                        "listed": False,
                        "rank": None,
                        "status": "unranked",
                        "submission_id": None,
                        "board_submission_id": None,
                        "score": None,
                        "live_score": None,
                        "public_times_us": [],
                        "board_refreshed_at": now_iso,
                        **({"leader_score": frontier_top1} if frontier_top1 is not None else {}),
                    }
                    snap[title] = snap_entry
                    snap_updates[title] = snap_entry

                updated_problems[title] = {
                    "listed": our_row is not None,
                    "ranking_total": ranking_total,
                    "board_submission_id": our_row.get("submission_id") if our_row else None,
                    "problem_id": pid,
                    "tbest": tbest_list,
                    "tbest_delta_pct": tbest_delta_pct,
                    "total_testcase_count": total_cases,
                    "frontier_top1": frontier_top1,
                    "frontier_top5": frontier_top5,
                    "frontier_tiers": frontier_tiers,
                    "frontier_scores": frontier_scores,
                    "our_score": our_row.get("score") if our_row else None,
                    "our_rank": our_row.get("rank") if our_row else None,
                    "our_status": our_row.get("status") if our_row else None,
                    "our_public_times_us": our_times,
                }

            payload = {
                "scope": scope,
                "schema_version": 1,
                "fetched_at": now_iso,
                "attempt_at": now_iso,
                "trigger_reason": "manual_force" if force else fresh2["reason"],
                "problems": updated_problems,
                "score_drifts": drift_alerts,
            }
            if board_scope(workspace) != scope:
                return {"ok": True, "skipped": True, "reason": "team_changed"}
            _atomic_write_json(bp, payload)
            try:
                _record_decay_anchors(workspace, updated_problems, now_iso)
            except Exception:
                pass
            # Atomically sync `results/score-snapshot.json` for BOTH scoped (team) and unscoped
            # contests under `.score-snapshot.lock` so war-room, brief, report_views, and state_cache
            # stay aligned with the live board without cross-scope pollution.
            snap_path.parent.mkdir(parents=True, exist_ok=True)
            with (snap_path.parent / ".score-snapshot.lock").open("a") as snap_lock:
                fcntl.flock(snap_lock, fcntl.LOCK_EX)
                try:
                    if board_scope(workspace) == scope:
                        active_titles = {str(p.get("title") or "") for p in problems if p.get("title")}
                        if scope:
                            # Keep only the active contest/team's problems; never carry over another scope.
                            disk_snap = {} if scope_changed else (read_json(snap_path, {}) if snap_path.is_file() else {})
                            if not isinstance(disk_snap, dict):
                                disk_snap = {}
                            merged_snap: dict[str, Any] = {
                                k: v for k, v in disk_snap.items()
                                if k in active_titles and isinstance(v, dict)
                            }
                            refresh_dt = parse_iso(now_iso)
                            for title_k, fresh_row in snap_updates.items():
                                disk_row = disk_snap.get(title_k)
                                if (isinstance(disk_row, dict) and refresh_dt is not None
                                        and disk_row.get("submission_id")
                                        and str(disk_row.get("submission_id")) != str(fresh_row.get("submission_id") or "")):
                                    disk_sub_dt = parse_iso(disk_row.get("submission_time"))
                                    if disk_sub_dt is not None and disk_sub_dt > refresh_dt:
                                        merged_snap[title_k] = disk_row
                                        continue
                                merged_snap[title_k] = fresh_row
                            _atomic_write_json(snap_path, merged_snap)
                        else:
                            disk_snap = read_json(snap_path, {}) if snap_path.is_file() else {}
                            if not isinstance(disk_snap, dict):
                                disk_snap = {}
                            merged_snap = dict(disk_snap)
                            merged_snap.update(snap_updates)
                            _atomic_write_json(snap_path, merged_snap)
                finally:
                    fcntl.flock(snap_lock, fcntl.LOCK_UN)

            calibrated_ok = False
            if recalibrate:
                try:
                    py_exe = resolve_python_exe(workspace)
                    proc = subprocess.run(
                        [py_exe, "-m", "scheduler.cli_bridge", "calibrate", "--workspace", str(workspace)],
                        cwd=str(SUPERVISOR_ROOT),
                        capture_output=True,
                        text=True,
                        timeout=600.0,
                    )
                    calibrated_ok = proc.returncode == 0
                except Exception:
                    calibrated_ok = False

            invalidate_ttl_cache("scheduler_bridge")
            try:
                from . import ranking_service
                ranking_service.refresh_async(workspace, force=True)
            except Exception:
                pass

            return {
                "ok": True,
                "skipped": False,
                "fetched_at": now_iso,
                "trigger_reason": payload["trigger_reason"],
                "problems_refreshed": len(updated_problems),
                "recalibrated": calibrated_ok,
                "score_drifts": drift_alerts,
                "problems": updated_problems,
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:300], **fresh}
        finally:
            try:
                fcntl.flock(lf, fcntl.LOCK_UN)
            except Exception:
                pass


def refresh_if_stale_async(
    workspace: Path,
    max_age_hours: float = DEFAULT_STALE_HOURS,
    *,
    score_drift: float | None = None,
    on_refreshed: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Non-blocking drift check (24h OR weighted-vs-team-board divergence) for `opsb status` / daemon."""
    fresh = inspect_board_freshness(workspace, max_age_hours=max_age_hours, score_drift=score_drift)
    if os.environ.get("OPSB_DISABLE_BOARD_REFRESH") == "1" or not fresh["should_refresh"]:
        return {**fresh, "auto_triggered": False}

    ws = workspace.expanduser().resolve()
    with _bg_lock:
        if ws in _bg_running:
            return {**fresh, "auto_triggered": False}
        _bg_running.add(ws)

    def _run() -> None:
        try:
            res = refresh_board_and_recalibrate(
                ws, force=False, max_age_hours=max_age_hours, recalibrate=True, score_drift=score_drift
            )
            if isinstance(res, dict) and res.get("ok") and not res.get("skipped") and on_refreshed is not None:
                try:
                    on_refreshed()
                except Exception:
                    pass
        finally:
            with _bg_lock:
                _bg_running.discard(ws)

    threading.Thread(target=_run, daemon=True, name="opsb-board-refresh-24h").start()
    return {**fresh, "auto_triggered": True}
