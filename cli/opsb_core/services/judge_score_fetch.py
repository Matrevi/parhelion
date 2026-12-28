"""Shared Judge strict submission-ID ranking match, retry & snapshot helpers (V3-025 / V3-028)."""
from __future__ import annotations

import datetime
import fcntl
import json
import math
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from ..device_env import device_text

NON_TERMINAL_JUDGE_STATUSES = {
    "Running",
    "Queued",
    "Pending",
    "Waiting",
    "Compiling",
    "Building",
    "Judging",
    "Testing",
    "Created",
    "Init",
}

TERMINAL_JUDGE_STATUSES = {
    "Pass",
    "Accepted",
    "Fail",
    "Wrong Answer",
    "Compile Error",
    "Runtime Error",
    "Time Limit Exceeded",
    "Memory Limit Exceeded",
    "System Error",
}

DEFAULT_RANKING_RETRY_DELAYS: tuple[float, ...] = (2.0, 3.0, 4.0, 5.0)
DEFAULT_MAX_RANKING_PAGES: int = 200
RETRYABLE_HTTP_STATUSES: frozenset[int] = frozenset({429, 502, 503, 504})


class RankingPageFetchError(RuntimeError):
    """Structured HTTP/transport failure raised by a ranking page fetcher."""

    def __init__(
        self,
        status_code: int | None = None,
        message: str = "",
        *,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message or f"ranking page fetch failed (status={status_code})")
        self.status_code = status_code
        self.retry_after = retry_after


def _parse_retry_after(headers: Any) -> float | None:
    if headers is None or not hasattr(headers, "get"):
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return min(15.0, max(0.5, val))


def _retry_info_from_exc(exc: BaseException) -> tuple[bool, int | None, float | None]:
    if isinstance(exc, RankingPageFetchError):
        retryable = exc.status_code is None or exc.status_code in RETRYABLE_HTTP_STATUSES
        return retryable, exc.status_code, exc.retry_after
    if isinstance(exc, urllib.error.HTTPError):
        code = int(exc.code) if exc.code is not None else None
        return (code in RETRYABLE_HTTP_STATUSES), code, _parse_retry_after(getattr(exc, "headers", None))
    if isinstance(exc, (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError)):
        return True, None, None
    return False, None, None


def _backoff_delay(attempt: int, status_code: int | None, retry_after: float | None) -> float:
    if retry_after is not None:
        return min(12.0, max(0.5, retry_after))
    if status_code == 429:
        # Judge nginx limit_req uses burst≈5 + leaky refill (~1-2s per slot); avoid rapid 429 storms.
        return min(10.0, 1.2 * (1.6 ** attempt))
    return min(8.0, 0.5 * (1.8 ** attempt))


def _parse_iso(ts: str | None) -> datetime.datetime | None:
    if not ts:
        return None
    try:
        return datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None


def _read_json(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def fetch_json_with_cookie(
    base_url: str,
    cookie: str,
    path: str,
    timeout: float = 10.0,
    *,
    max_retries: int = 4,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    url = base_url.rstrip("/") + path
    headers = {
        "Accept": "application/json",
        "Cookie": cookie,
        "User-Agent": "opsb-sync-reconciler/1.0",
    }
    for attempt in range(max(0, int(max_retries)) + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            retryable, status_code, retry_after = _retry_info_from_exc(exc)
            if not retryable or attempt >= max_retries:
                raise
            sleep_fn(_backoff_delay(attempt, status_code, retry_after))


def resolve_problem_id(workspace: Path, title: str) -> str | None:
    for cand in (workspace / "opsb.workspace.json", workspace / device_text("work_prefix") / "problems.json"):
        data = _read_json(cand)
        probs = data.get("problems") if isinstance(data, dict) else data
        if isinstance(probs, list):
            for p in probs:
                if isinstance(p, dict) and p.get("title") == title and p.get("problem_id"):
                    return str(p["problem_id"])
    return None


def _row_team_name(row: dict[str, Any]) -> str:
    direct = row.get("team_name")
    if direct:
        return str(direct).strip()
    team = row.get("team")
    if isinstance(team, dict) and team.get("team_name"):
        return str(team["team_name"]).strip()
    return ""


def _row_belongs_to_team(row: dict[str, Any], team_user_ids: set[str], team_name: str = "") -> bool:
    uid = str(row.get("user_id") or "").strip()
    if uid and team_user_ids and uid in team_user_ids:
        return True
    wanted = (team_name or "").strip()
    if wanted:
        r_team = _row_team_name(row)
        if r_team and r_team == wanted:
            return True
    return False


def pick_best_team_ranking_row(
    rows: Any,
    team_user_ids: set[str],
    team_name: str = "",
) -> dict[str, Any] | None:
    """Return the highest-scoring ranking row belonging to our team across all teammate accounts."""
    if not isinstance(rows, list):
        return None
    best: dict[str, Any] | None = None
    best_score = -1.0
    for row in rows:
        if not isinstance(row, dict):
            continue
        if not _row_belongs_to_team(row, team_user_ids, team_name=team_name):
            continue
        sc = extract_numeric_score(row)
        sc_val = sc if sc is not None else 0.0
        if best is None or sc_val > best_score:
            best = row
            best_score = sc_val
    return best


def match_ranking_row_by_sid(rows: Any, sid: str) -> dict[str, Any] | None:
    """Strictly match a ranking row by `submission_id`/`sid`/`_id` (never fallback to `user_id`)."""
    target = str(sid or "").strip()
    if not target or not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict):
            continue
        r_sid = str(row.get("submission_id") or row.get("sid") or row.get("_id") or "").strip()
        if r_sid and r_sid == target:
            return row
    return None


def extract_numeric_score(obj: Any) -> float | None:
    """Safely extract a finite numeric `score` from a submission detail or ranking row."""
    if not isinstance(obj, dict):
        return None
    raw = obj.get("score")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _latest_replay_allowed() -> bool:
    """4.3 P22 ``judge.reconstruct_latest``: the per-case formula does not depend on the board mode.

    Under ``latest`` the board shows the last submission, so another submission's score cannot bound
    this one, but the replay itself still only needs this submission's own times and the ranking's
    tbest. The switch keeps 4.2.1's best-only rule for a deployment that wants it.
    """
    try:
        from .judge_rules import reconstruct_latest_enabled

        return reconstruct_latest_enabled()
    except Exception:  # noqa: BLE001 - a broken config must not disable the reconstructor
        return True


def reconstruct_timing_score(detail: dict, rule: dict, ranking: dict) -> dict | None:
    """Replay Judge's ordinary log-time scoring against one ranking snapshot.

    Any board mode is replayed (4.3 P22); ``judge.reconstruct_latest=false`` restores the 4.2.1
    best-only gate.
    """
    tests = ranking.get("testcases")
    if (rule.get("_id") != detail.get("problem_id") or rule.get("score_mode") != 1
            or (rule.get("ranking_submission_mode") != "best" and not _latest_replay_allowed())
            or rule.get("use_baseline") is not False or detail.get("status") != "Pass"
            or detail.get("valid") is not True or detail.get("public_only") or detail.get("judge_missing_cases")
            or "judge_revision" not in detail or rule.get("judge_revision") != detail["judge_revision"]
            or not isinstance(tests, list) or not tests or len(tests) != ranking.get("total_testcase_count")
            or rule.get("ranking_testcase_count") not in (None, len(tests))):
        return None

    def positive(value):
        return type(value) in (int, float) and math.isfinite(value) and value > 0

    best = {}
    for case in tests:
        if (not isinstance(case, dict) or case.get("type") != "default" or "tbest" not in case
                or (case["tbest"] is not None and not positive(case["tbest"]))
                or any(case.get(flag) for flag in ("hidden", "ranking_excluded", "unavailable"))):
            return None
        key = case.get("_id")
        if not key or key in best:
            return None
        best[key] = case["tbest"]

    # A restricted ranking can return only its public subset. Check the problem's own roster too.
    roster = rule.get("testcases")
    if not isinstance(roster, list) or len(roster) != len(best):
        return None
    roster_ids = set()
    for ref in roster:
        case = ref.get("testcase_id") if isinstance(ref, dict) else ref
        if isinstance(case, dict):
            case = case.get("_id")
        if not isinstance(case, str):
            return None
        roster_ids.add(case)
    if roster_ids != best.keys():
        return None

    def replay(rows):
        if not isinstance(rows, list) or len(rows) != len(best):
            return None
        times = {}
        for row in rows:
            if not isinstance(row, dict) or row.get("testcase_status") != "Pass" or "time" not in row:
                return None
            key = row.get("testcase_id")
            if key not in best or key in times:
                return None
            if best[key] is None:
                if row["time"] is not None or row.get("score") != 0:
                    return None
            elif not positive(row["time"]) or row["time"] < best[key]:
                return None
            times[key] = row["time"]
        points = [100 / (1 + math.log(times[k] / base) / math.log(1.5)) for k, base in best.items() if base is not None]
        return round(math.fsum(points) / len(best), 2) if points else None

    score = replay(detail.get("result"))
    if score is None:
        return None
    checked = 0
    for row in ranking.get("rows") or []:
        if not isinstance(row, dict) or row.get("status") != "Pass":
            continue
        recorded = extract_numeric_score(row)
        computed = replay(row.get("result"))
        if recorded is None or computed is None:
            continue
        if abs(computed - recorded) > 0.000001:
            return None
        checked += 1
    if not checked:
        return None
    return {"score": score, "formula": "judge_log1p5_mean", "case_count": len(best),
            "reference_rows": checked, "tbest_by_case": best,
            "time_by_case": {row["testcase_id"]: row["time"] for row in detail["result"]}}


def extract_case_results(sub_detail: Any) -> list[dict[str, Any]]:
    """Per-case verdicts of a submission detail, in the judge's order (every status, not only Pass)."""
    rows = sub_detail.get("result") if isinstance(sub_detail, dict) else None
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not row.get("testcase_id"):
            continue
        values = {}
        for key, field in (("time_us", "time"), ("tbest_us", "best_time")):
            raw = row.get(field)
            ok = type(raw) in (int, float) and math.isfinite(raw)
            values[key] = float(raw) if ok else None
        out.append({"testcase_id": str(row["testcase_id"]),
                    "status": row.get("testcase_status") or row.get("status"), **values})
    return out


def receipts_module():
    """``scheduler.receipts``, the one reader of receipt rows (repository root put on the path)."""
    import sys

    from ..config import SUPERVISOR_ROOT

    if str(SUPERVISOR_ROOT) not in sys.path:
        sys.path.insert(0, str(SUPERVISOR_ROOT))
    from scheduler import receipts

    return receipts


def normalize_receipt(row: dict[str, Any]) -> dict[str, Any]:
    """Add the canonical receipt fields of ``scheduler.receipts`` before a row is appended."""
    return receipts_module().normalize(row)


def ingest_failed_receipt(workspace: Path, row: dict[str, Any]) -> dict[str, Any] | None:
    """After a WA/RE verdict is appended, plan its local reproducers (``scheduler.wa_repro``; CPU only).

    Never raises: a reproducer problem must not lose or delay the receipt itself.
    """
    if row.get("status") not in ("Wrong Answer", "Runtime Error"):
        return None
    try:
        receipts_module()
        from scheduler import wa_repro

        return wa_repro.ingest(workspace, row)
    except Exception as exc:  # noqa: BLE001
        return {"applied": False, "reason": f"{type(exc).__name__}: {exc}"}


def extract_public_times(sub_detail: Any, rank_row: Any = None) -> tuple[list[float], list[float]]:
    """Extract first 5 public testcase times & tbest from submission detail / ranking row."""
    sub_res = (sub_detail.get("result") or []) if isinstance(sub_detail, dict) else []
    pub_times = [float(r["time"]) for r in sub_res if isinstance(r, dict) and r.get("time") is not None][:5]
    pub_tbest = [float(r["best_time"]) for r in sub_res if isinstance(r, dict) and r.get("best_time") is not None][:5]
    if not pub_times and isinstance(rank_row, dict):
        rr_res = rank_row.get("result") or []
        if rr_res and isinstance(rr_res[0], dict):
            pub_times = [float(x["time"]) for x in rr_res if isinstance(x, dict) and x.get("time") is not None][:5]
        else:
            pub_times = [float(t) for t in (rank_row.get("times") or [])[:5] if t is not None]
    return pub_times, pub_tbest


def estimate_public_score_hint(sub_detail: Any) -> float | None:
    """Estimate approximate leaderboard score from submission detail for score-guided page jumping."""
    direct = extract_numeric_score(sub_detail)
    if direct is not None and direct > 0.0:
        return round(min(100.0, direct), 2)
    if not isinstance(sub_detail, dict):
        return None
    sub_res = sub_detail.get("result")
    if not isinstance(sub_res, list):
        return None
    pts: list[float] = []
    ln_1p5 = math.log(1.5)
    for row in sub_res:
        if not isinstance(row, dict):
            continue
        t_raw, b_raw = row.get("time"), row.get("best_time")
        if type(t_raw) not in (int, float) or type(b_raw) not in (int, float):
            continue
        t_val, b_val = float(t_raw), float(b_raw)
        if not (math.isfinite(t_val) and math.isfinite(b_val) and t_val > 0.0 and b_val > 0.0):
            continue
        ratio = max(1.0, t_val / b_val)
        pts.append(100.0 / (1.0 + math.log(ratio) / ln_1p5))
    if not pts:
        return None
    return round(max(0.0, min(100.0, math.fsum(pts) / len(pts))), 2)


def _is_team_aggregated_row(row: Any) -> bool:
    """Return True when a ranking row represents a team-aggregated leaderboard entry (1 row per team)."""
    if not isinstance(row, dict):
        return False
    team = row.get("team")
    return isinstance(team, dict) and bool(team.get("_id") or team.get("team_id") or team.get("team_name"))


def _page_score_range(rows: Any) -> tuple[float | None, float | None]:
    if not isinstance(rows, list) or not rows:
        return None, None
    top: float | None = None
    bottom: float | None = None
    for row in rows:
        sc = extract_numeric_score(row)
        if sc is not None:
            top = sc
            break
    for row in reversed(rows):
        sc = extract_numeric_score(row)
        if sc is not None:
            bottom = sc
            break
    return top, bottom


def _fetch_page_resilient(
    fetch_page: Callable[[int], Any],
    page: int,
    *,
    page_retries: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any] | None, bool]:
    """Fetch a single ranking page with retry on HTTP 429 / 502-504 / transient network failures."""
    last_retryable = False
    for attempt in range(max(0, int(page_retries)) + 1):
        try:
            payload = fetch_page(page)
        except Exception as exc:
            retryable, status_code, retry_after = _retry_info_from_exc(exc)
            last_retryable = retryable
            if not retryable or attempt >= page_retries:
                return None, last_retryable
            sleep_fn(_backoff_delay(attempt, status_code, retry_after))
            continue
        if isinstance(payload, dict) and ("rows" in payload or "pages" in payload):
            return payload, False
        return None, False
    return None, last_retryable


def _scan_ranking_core(
    fetch_page: Callable[[int], Any],
    sid: str,
    *,
    team_user_ids: set[str] | None = None,
    team_name: str = "",
    max_pages: int = DEFAULT_MAX_RANKING_PAGES,
    score_hint: float | None = None,
    page_retries: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool, bool]:
    """Full-board ranking scan with score-guided interpolation jump and per-page 429 resilience.

    Returns ``(sid_row, best_team_row, page1_ok, page1_retryable)``.
    """
    track_team = team_user_ids is not None
    uids = team_user_ids or set()
    limit_pages = max(1, int(max_pages))
    hint: float | None = None
    if isinstance(score_hint, (int, float)) and not isinstance(score_hint, bool) and math.isfinite(float(score_hint)):
        hint = float(score_hint)

    sid_row: dict[str, Any] | None = None
    sid_page: int | None = None
    best_team_row: dict[str, Any] | None = None
    best_team_score = -1.0
    best_team_page: int | None = None

    def _inspect_rows(page: int, rows: Any) -> None:
        nonlocal sid_row, sid_page, best_team_row, best_team_score, best_team_page
        if track_team:
            cand_team = pick_best_team_ranking_row(rows, uids, team_name=team_name)
            if cand_team is not None:
                sc = extract_numeric_score(cand_team)
                sc_val = sc if sc is not None else 0.0
                if (best_team_row is None
                        or sc_val > best_team_score
                        or (sc_val == best_team_score and (best_team_page is None or page < best_team_page))):
                    best_team_row = cand_team
                    best_team_score = sc_val
                    best_team_page = page
        if sid_row is None:
            matched = match_ranking_row_by_sid(rows, sid)
            if matched is not None:
                sid_row = matched
                sid_page = page

    payload1, retryable1 = _fetch_page_resilient(fetch_page, 1, page_retries=page_retries, sleep_fn=sleep_fn)
    if payload1 is None:
        return None, None, False, retryable1
    rows1 = payload1.get("rows") or []
    _inspect_rows(1, rows1)
    try:
        total_pages = min(max(1, int(payload1.get("pages") or 1)), limit_pages)
    except (TypeError, ValueError):
        total_pages = 1

    if sid_row is None and total_pages > 1 and rows1:
        visited: set[int] = {1}

        def _visit(page: int) -> tuple[dict[str, Any] | None, list[Any]]:
            visited.add(page)
            payload, _ = _fetch_page_resilient(fetch_page, page, page_retries=page_retries, sleep_fn=sleep_fn)
            if payload is None:
                return None, []
            rows = payload.get("rows") or []
            _inspect_rows(page, rows)
            return payload, rows

        if hint is not None and total_pages >= 3:
            # Phase 1: Score-guided interpolation jump straight to the likely page (2-3 reqs instead of 7-9).
            lo, hi = 2, total_pages
            _, p1_bot = _page_score_range(rows1)
            hi_score = p1_bot
            lo_score = 0.0
            anchor: int | None = None
            while lo <= hi and sid_row is None:
                if hi_score is not None and hi_score > lo_score:
                    frac = max(0.0, min(1.0, (hi_score - hint) / (hi_score - lo_score)))
                    guess = lo + int(round(frac * (hi - lo)))
                else:
                    guess = (lo + hi) // 2
                guess = max(lo, min(hi, guess))
                if guess in visited:
                    anchor = guess
                    break
                payload, rows = _visit(guess)
                if sid_row is not None:
                    break
                if payload is None or not rows:
                    anchor = guess
                    break
                pg_top, pg_bot = _page_score_range(rows)
                if pg_top is not None and hint > pg_top + 1e-6:
                    hi = guess - 1
                    lo_score = pg_top
                elif pg_bot is not None and hint < pg_bot - 1e-6:
                    lo = guess + 1
                    hi_score = pg_bot
                else:
                    anchor = guess
                    break

            # Phase 2: Expanding outward sweep across all remaining unvisited pages (full-board coverage).
            if sid_row is None:
                center = anchor if anchor is not None else max(2, min(total_pages, lo))
                max_dist = max(center - 2, total_pages - center)
                for dist in range(0, max_dist + 1):
                    cands = (center,) if dist == 0 else (center + dist, center - dist)
                    for cand in cands:
                        if 2 <= cand <= total_pages and cand not in visited:
                            _visit(cand)
                            if sid_row is not None:
                                break
                    if sid_row is not None:
                        break
        else:
            # Sequential scan across pages 2..total_pages; single-page errors never abort later pages.
            for page in range(2, total_pages + 1):
                if page in visited:
                    continue
                _visit(page)
                if sid_row is not None:
                    break

        # Preserve global team-best invariant if score-guided jump skipped earlier pages in multi-user contests.
        if (track_team
                and sid_row is not None
                and sid_page is not None
                and sid_page > 1
                and best_team_page != 1
                and not _is_team_aggregated_row(sid_row)
                and (len(uids) > 1 or bool((team_name or "").strip()))):
            upper = min(sid_page, best_team_page) if best_team_page is not None else sid_page
            for page in range(2, upper):
                if page in visited:
                    continue
                prev_best_page = best_team_page
                _visit(page)
                if best_team_page is not None and best_team_page == page and best_team_page != prev_best_page:
                    # Pages are descending by score: the first earlier page containing a team row holds the best score.
                    break

    if track_team:
        if best_team_row is None:
            best_team_row = sid_row
        elif sid_row is not None:
            sid_sc = extract_numeric_score(sid_row)
            if sid_sc is not None and sid_sc > best_team_score:
                best_team_row = sid_row
    return sid_row, best_team_row, True, False


def scan_ranking_pages(
    fetch_page: Callable[[int], Any],
    sid: str,
    *,
    max_pages: int = DEFAULT_MAX_RANKING_PAGES,
    score_hint: float | None = None,
    page_retries: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    """Scan ranking pages 1..min(total_pages, max_pages) strictly matching `sid`."""
    sid_row, _, _, _ = _scan_ranking_core(
        fetch_page,
        sid,
        team_user_ids=None,
        max_pages=max_pages,
        score_hint=score_hint,
        page_retries=page_retries,
        sleep_fn=sleep_fn,
    )
    return sid_row


def scan_ranking_for_sid_and_team(
    fetch_page: Callable[[int], Any],
    sid: str,
    team_user_ids: set[str],
    team_name: str = "",
    *,
    max_pages: int = DEFAULT_MAX_RANKING_PAGES,
    score_hint: float | None = None,
    page_retries: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Scan ranking pages for both the exact `sid` row AND the team's highest-scoring active row.

    Ranking pages are ordered by `score` descending. When `score_hint` is supplied, jumps straight
    to the predicted score bracket to minimize requests and avoid rate limits, while preserving
    full-board coverage and the team-best active row invariant.
    """
    sid_row, best_team_row, _, _ = _scan_ranking_core(
        fetch_page,
        sid,
        team_user_ids=team_user_ids,
        team_name=team_name,
        max_pages=max_pages,
        score_hint=score_hint,
        page_retries=page_retries,
        sleep_fn=sleep_fn,
    )
    return sid_row, best_team_row


def fetch_ranking_row_with_retry(
    fetch_page: Callable[[int], Any],
    sid: str,
    *,
    status: str = "Pass",
    retry_delays: tuple[float, ...] = DEFAULT_RANKING_RETRY_DELAYS,
    max_pages: int = DEFAULT_MAX_RANKING_PAGES,
    score_hint: float | None = None,
    page_retries: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    """Strict `sid` ranking scan with short backoff retry on `Pass` async ranking lag."""
    row, _, page1_ok, page1_retryable = _scan_ranking_core(
        fetch_page,
        sid,
        team_user_ids=None,
        max_pages=max_pages,
        score_hint=score_hint,
        page_retries=page_retries,
        sleep_fn=sleep_fn,
    )
    if row is not None or status != "Pass" or (not page1_ok and not page1_retryable):
        return row
    for delay in retry_delays:
        if delay > 0:
            sleep_fn(delay)
        row, _, page1_ok, page1_retryable = _scan_ranking_core(
            fetch_page,
            sid,
            team_user_ids=None,
            max_pages=max_pages,
            score_hint=score_hint,
            page_retries=page_retries,
            sleep_fn=sleep_fn,
        )
        if row is not None or (not page1_ok and not page1_retryable):
            return row
    return None


def fetch_ranking_sid_and_team_with_retry(
    fetch_page: Callable[[int], Any],
    sid: str,
    team_user_ids: set[str],
    team_name: str = "",
    *,
    status: str = "Pass",
    retry_delays: tuple[float, ...] = DEFAULT_RANKING_RETRY_DELAYS,
    max_pages: int = DEFAULT_MAX_RANKING_PAGES,
    score_hint: float | None = None,
    page_retries: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Fetch both exact `sid` row and team-best board row with retry on `Pass` async ranking lag."""
    sid_row, team_row, page1_ok, page1_retryable = _scan_ranking_core(
        fetch_page,
        sid,
        team_user_ids=team_user_ids,
        team_name=team_name,
        max_pages=max_pages,
        score_hint=score_hint,
        page_retries=page_retries,
        sleep_fn=sleep_fn,
    )
    if sid_row is not None or status != "Pass" or (not page1_ok and not page1_retryable):
        return sid_row, team_row
    for delay in retry_delays:
        if delay > 0:
            sleep_fn(delay)
        sid_row, team_row, page1_ok, page1_retryable = _scan_ranking_core(
            fetch_page,
            sid,
            team_user_ids=team_user_ids,
            team_name=team_name,
            max_pages=max_pages,
            score_hint=score_hint,
            page_retries=page_retries,
            sleep_fn=sleep_fn,
        )
        if sid_row is not None or (not page1_ok and not page1_retryable):
            return sid_row, team_row
    return sid_row, team_row


def resolve_score_and_times(
    sub_detail: Any,
    rank_row: Any,
    status: str,
) -> tuple[float | int | None, list[float], list[float]]:
    """Prefer strict ranking row score/times, falling back safely to numeric `sub_detail['score']`."""
    pub_times, pub_tbest = extract_public_times(sub_detail, rank_row)
    if status != "Pass":
        return 0, pub_times, pub_tbest
    score = extract_numeric_score(rank_row)
    if score is None:
        score = extract_numeric_score(sub_detail)
    return score, pub_times, pub_tbest


def update_score_snapshot(
    workspace: Path,
    title: str,
    sid: str,
    status: str,
    score: float | int | None,
    rank: Any,
    pub_times: list[float],
    pub_tbest: list[float],
    submitted_at: str = "",
    *,
    require_current_check: bool = True,
) -> bool:
    """Update `results/score-snapshot.json` atomically when `sid` is current/newer."""
    snap_path = workspace / "results" / "score-snapshot.json"
    if not snap_path.is_file():
        return False
    with (snap_path.parent / ".score-snapshot.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        snap = _read_json(snap_path, {})
        if not isinstance(snap, dict):
            return False
        prev = snap.get(title) if isinstance(snap.get(title), dict) else {}
        prev_sid = str(prev.get("submission_id") or "")
        prev_dt = _parse_iso(prev.get("submission_time"))
        cur_dt = _parse_iso(submitted_at)
        if require_current_check:
            should_update = (prev_sid == sid) or (not prev_dt) or (cur_dt is not None and cur_dt >= prev_dt)
            if not should_update:
                return False

        new_rank = rank if rank is not None else (prev.get("rank") if prev_sid == sid else None)
        new_score = (score if score is not None else (prev.get("score") if prev_sid == sid else None)) if status == "Pass" else 0
        sub_time = prev.get("submission_time")
        if submitted_at and (not sub_time or (cur_dt is not None and (prev_dt is None or cur_dt >= prev_dt))):
            sub_time = submitted_at

        snap[title] = {
            **prev,
            "rank": new_rank,
            "status": status,
            "submission_id": sid,
            "board_submission_id": sid,
            "score": new_score,
            "live_score": new_score,
            "public_times_us": pub_times if pub_times else prev.get("public_times_us", []),
            **({"public_tbest_us": pub_tbest} if pub_tbest else {}),
            **({"submission_time": sub_time} if sub_time else {}),
        }
        atomic_write_json(snap_path, snap)
        return True
