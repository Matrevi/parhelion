"""Contest metadata, slim board-summary cache, and 50-case operator telemetry."""
from __future__ import annotations

import json
import math
import os
import re
import statistics
import threading
from collections import Counter
from pathlib import Path
from typing import Any

from ..config import CACHE_DIR, CONFIG_DIR, DEFAULT_DIFFICULTIES, parse_iso, read_json, read_jsonl, utc_now
from ..device_env import device_text
from .calibration_service import build_problem_calibration
from .git_fast import read_head_fast
from .judge_score_fetch import TERMINAL_JUDGE_STATUSES, extract_numeric_score
from .sync_reconciler import collapse_reconciled_outcomes, is_sync_error_outcome


#: Fallback contest title when the deployment does not name its organisation/track.
DEFAULT_CONTEST_TITLE = "算子开发赛道"


def default_contest_title() -> str:
    """Legacy contest title; the org and track names are deployment facts, not source facts."""
    org = device_text("contest_org")
    track = device_text("contest_track")
    if org and track:
        return f"第十一届{org}ICT大赛｜{track}AI算子开发赛道（决赛）"
    return DEFAULT_CONTEST_TITLE


def escape_advice(latest_status):
    return "VERIFY NEW CANDIDATE" if latest_status == "Pass" else "ESCAPE LOCK"


def case_run_summary(folder: Path, repo: Path) -> dict:
    summary = dict(read_json(folder / "latest-bench.json", {}) or {})
    spec = read_json(repo / "bench/cases_perf.json", {}) or {}
    groups = {}
    for field in ("buckets", "public_anchors", "hidden_buckets"):
        for bucket in spec.get(field, []) if isinstance(spec, dict) else []:
            if isinstance(bucket, dict) and isinstance(bucket.get("id"), str):
                groups[bucket["id"]] = {"label": bucket["id"], "stratum": bucket.get("stratum"), "members": []}
    rid = summary.get("run_id", "")
    if isinstance(rid, str) and re.fullmatch(r"[0-9a-f]{32}", rid):
        report = read_json(folder / "bench-runs" / rid / "report.json", {}) or {}
        if report.get("sha") == folder.name and report.get("run_id") == rid and report.get("title") == folder.parent.name:
            for case in report.get("cases", []):
                samples = case.get("device_us") or []
                member = {"id": case["id"], "name": case.get("name", ""), "status": case["status"],
                          "us": statistics.median(samples) if samples else None}
                for label in case.get("buckets", []):
                    group = groups.setdefault(label, {"label": label, "members": []})
                    group["members"].append(member)
    summary["buckets"] = list(groups.values())
    return summary


def resolve_workspace_meta(workspace: Path) -> dict[str, Any]:
    workspace = workspace.expanduser().resolve()
    clean_manifest = read_json(workspace / "opsb.workspace.json")
    if isinstance(clean_manifest, dict):
        cid = clean_manifest.get("contest_id", "")
        owner = clean_manifest.get("git_owner", "winbeau")
        g_slug = clean_manifest.get("group_slug") or "public"
        c_slug = clean_manifest.get("contest_slug") or ""
        c_url = clean_manifest.get("contest_url") or (
            f"{device_text('judge_base')}/{g_slug}/{c_slug}" if c_slug else device_text("judge_base")
        )
        return {
            "workspace": str(workspace),
            "layout": clean_manifest.get("layout", "clean-agents-first"),
            "contest_id": cid,
            "title": clean_manifest.get("title", workspace.name),
            "team_name": clean_manifest.get("team_name") or "",
            "git_owner": owner,
            "repo_prefix": clean_manifest.get("repo_prefix", ""),
            "npu_ssh_host": clean_manifest.get("npu_ssh_host", "npu"),
            "contest_url": c_url,
            "gitcode_url": f"https://gitcode.com/{owner}",
            "problems": clean_manifest.get("problems", []),
        }

    contest_detail = read_json(workspace / "results" / "scoring-evidence" / "contest-detail.json", {})
    problems_all = read_json(workspace / "results" / "scoring-evidence" / "problems-all.json", {})
    legacy_prefix = device_text("work_prefix")
    legacy_problems = read_json(workspace / legacy_prefix / "problems.json", [])

    normalized = []
    for p in legacy_problems:
        title = p["title"]
        slug = p.get("slug", title.lower())
        p_meta = problems_all.get(title, {}) if isinstance(problems_all, dict) else {}
        diff = int(p_meta.get("difficulty") or DEFAULT_DIFFICULTIES.get(title, 2))
        normalized.append(
            {
                "title": title,
                "slug": slug,
                "repo_slug": f"{legacy_prefix}-{slug}",
                "problem_id": p.get("problem_id", ""),
                "numeric_id": p.get("ID"),
                "difficulty": diff,
                "sdk_version": p.get("sdk_version", "9.1.0"),
                "path": p.get("path", f"{legacy_prefix}/{title}"),
            }
        )

    cid = contest_detail.get("id") or contest_detail.get("_id") or contest_detail.get("name") or ""
    g_slug = str(contest_detail.get("group_name") or "public").strip("/")
    c_slug = str(contest_detail.get("name") or cid).strip("/")
    contest_url = f"{device_text('judge_base')}/{g_slug}/{c_slug}"
    for item in normalized:
        item["problem_url"] = f"{contest_url}/{item['slug']}"
    return {
        "workspace": str(workspace),
        "layout": "legacy-multi-repo" if legacy_problems else "uninitialized",
        "contest_id": cid,
        "title": contest_detail.get("title") or default_contest_title(),
        "team_name": (contest_detail.get("signup_status") or {}).get("team_name") or "",
        "git_owner": "winbeau",
        "repo_prefix": legacy_prefix,
        "npu_ssh_host": "npu",
        "contest_url": contest_url,
        "gitcode_url": "https://gitcode.com/winbeau",
        "problems": normalized,
    }


def load_slim_boards(board_path: Path) -> dict[str, Any]:
    """Cache top-1 row, rank-tier cutoffs, and 50 testcase tbest entries keyed by file mtime (<0.5ms hit)."""
    if not board_path.is_file():
        return {}
    from .board_refresh_service import extract_frontier_scores, extract_frontier_tiers

    cache_path = CACHE_DIR / ".board_slim_cache.json"
    try:
        mtime = board_path.stat().st_mtime_ns
        if cache_path.is_file():
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if (cached.get("version") == 3 and cached.get("path") == str(board_path)
                    and cached.get("mtime") == mtime and isinstance(cached.get("boards"), dict)):
                return cached["boards"]
    except Exception:
        mtime = 0

    raw = read_json(board_path, {})
    boards_in = raw.get("boards", {}) if isinstance(raw, dict) else {}
    slim: dict[str, Any] = {}
    for title, b in boards_in.items():
        rows = b.get("rows") or []
        slim[title] = {
            "meta": b.get("meta") or {"total": len(rows)},
            "testcases": b.get("testcases") or [],
            "rows": [rows[0]] if rows else [],
            "rank_tiers": extract_frontier_tiers(rows),
            "frontier_scores": extract_frontier_scores(rows, limit=100),
        }
    try:
        CACHE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps({"version": 3, "path": str(board_path), "mtime": mtime, "boards": slim}, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, cache_path)
        finally:
            tmp.unlink(missing_ok=True)
    except Exception:
        pass
    return slim


def index_submission_history(workspace: Path) -> dict[str, Any]:
    """Aggregate problem timelines, best SHAs, 24h usage, and 12h circuit-breaker state."""
    results_dir = workspace / "results"
    score_table = read_json(results_dir / "scoring-evidence" / "my-score-table.json", [])
    outcome_rows = collapse_reconciled_outcomes(read_jsonl(results_dir / "submit-queue-outcome.jsonl"))

    now = utc_now()
    cutoff_24h = now.timestamp() - 86400
    cutoff_12h = now.timestamp() - 43200

    history_by_prob: dict[str, list[dict[str, Any]]] = {}
    sha_pass_scores: dict[tuple[str, str], list[float]] = {}
    by_receipt = {}
    legacy_by_run = {}

    for row in score_table:
        t, sha, at = row.get("title", ""), row.get("sha", ""), row.get("at", "")
        sc = extract_numeric_score(row)
        st = row.get("status", "Pass")
        entry = {
            "at": at,
            "sha": sha,
            "status": st,
            "score": sc,
            "public_pts": row.get("public_pts"),
            "hidden_pts": row.get("hidden_pts"),
            "note": "",
            "submission_id": row.get("submission_id"),
        }
        sid = entry["submission_id"]
        if sid and (previous := by_receipt.get((t, sid))):
            if sc is not None:
                previous["score"] = sc
            continue
        history_by_prob.setdefault(t, []).append(entry)
        if sid:
            by_receipt[t, sid] = entry
        elif sha and at:
            legacy_by_run.setdefault((t, sha, parse_iso(at)), []).append(entry)

    last_sub_dt = None
    used_24h = 0
    pressure_12h: dict[str, int] = {}
    consec_fail_12h: dict[str, int] = {}
    best_12h: dict[str, float] = {}

    chron = sorted(outcome_rows, key=lambda r: r.get("submitted_at") or r.get("finished_at") or r.get("queued_at") or "")
    # Older tables lack receipt IDs. Only join an unambiguous full run identity.
    run_counts = Counter((r.get("title"), r.get("sha"), parse_iso(r.get("submitted_at") or r.get("finished_at")))
                         for r in chron if r.get("status") != "skipped")
    for out in chron:
        t, sha, st = out.get("title", ""), out.get("sha", ""), out.get("status", "")
        sc = extract_numeric_score(out)
        sub_at = out.get("submitted_at") or out.get("finished_at")
        dt = parse_iso(sub_at)

        if st not in ("rejected", "skipped", "duplicate") and out.get("submission_id") and dt:
            ts = dt.timestamp()
            if last_sub_dt is None or dt > last_sub_dt:
                last_sub_dt = dt
            if ts >= cutoff_24h:
                used_24h += 1
            if ts >= cutoff_12h and not is_sync_error_outcome(out) and st != "sync_error":
                if st == "Pass" and sc is None:
                    consec_fail_12h[t] = 0
                elif st == "Pass" and sc > best_12h.get(t, -1.0):
                    best_12h[t] = sc
                    pressure_12h[t] = 0
                    consec_fail_12h[t] = 0
                else:
                    pressure_12h[t] = pressure_12h.get(t, 0) + 1
                    consec_fail_12h[t] = 0 if st == "Pass" else consec_fail_12h.get(t, 0) + 1

        if st == "skipped":
            continue
        sid = out.get("submission_id")
        entry = by_receipt.get((t, sid))
        run = (t, sha, dt)
        legacy = legacy_by_run.get(run, [])
        if entry is None and dt and run_counts[run] == len(legacy) == 1:
            entry = legacy[0]
        if entry is None:
            entry = {"public_pts": None, "hidden_pts": None}
            history_by_prob.setdefault(t, []).append(entry)
        if st in TERMINAL_JUDGE_STATUSES or entry.get("status") not in TERMINAL_JUDGE_STATUSES:
            entry["status"] = st
            if sc is not None or "score" not in entry:
                entry["score"] = sc
        entry.update(at=sub_at or entry.get("at") or out.get("queued_at", ""),
                     sha=sha or entry.get("sha", ""), submission_id=sid,
                     note=out.get("note") or entry.get("note", ""),
                     estimated_score=out.get("estimated_score"))
        if out.get("best_score_bound"):
            entry["best_score_bound"] = out["best_score_bound"]
        if out.get("timing_score"):
            entry["timing_score"] = out["timing_score"]

    raw_best_by_prob: dict[str, tuple[float, str, str]] = {}
    latest_sub_by_prob: dict[str, dict[str, Any]] = {}
    for t, h_list in history_by_prob.items():
        h_list.sort(key=lambda x: dt.timestamp() if (dt := parse_iso(x.get("at"))) else 0)
        prev_pass = 0.0
        prev_dt = None
        for h in h_list:
            sc = h.get("score")
            cur_dt = parse_iso(h.get("at"))
            if h.get("status") in TERMINAL_JUDGE_STATUSES:
                latest_sub_by_prob[t] = h
            if sc is not None:
                # Same-Epoch ΔS @ t_eval: discount prev_pass by ~0.48%/day across multi-day gaps
                eff_prev = prev_pass
                if prev_pass > 0 and prev_dt and cur_dt:
                    gap_days = max(0.0, (cur_dt - prev_dt).total_seconds() / 86400.0)
                    if gap_days >= 1.0:
                        eff_prev = prev_pass * max(0.84, 1.0 - 0.0048 * gap_days)
                h["delta"] = round(float(sc) - eff_prev, 2)
                if h.get("status") == "Pass" and float(sc) > 0:
                    sha_pass_scores.setdefault((t, h["sha"]), []).append(float(sc))
                    prev_pass = float(sc)
                    prev_dt = cur_dt
                    if float(sc) >= raw_best_by_prob.get(t, (0.0, "", ""))[0]:
                        raw_best_by_prob[t] = (float(sc), h["sha"], h.get("at") or "")
                elif h.get("status") in ("Wrong Answer", "Time Limit Exceeded", "Runtime Error", "Compile Error"):
                    prev_pass = 0.0
                    prev_dt = cur_dt
            else:
                h["delta"] = None

    return {
        "outcome_rows": outcome_rows,
        "history_by_prob": history_by_prob,
        "sha_pass_scores": sha_pass_scores,
        "raw_best_by_prob": raw_best_by_prob,
        "latest_sub_by_prob": latest_sub_by_prob,
        "last_submitted_dt": last_sub_dt,
        "used_24h": used_24h,
        "pressure_12h": pressure_12h,
        "consec_fail_12h": consec_fail_12h,
    }


def judge_case_count(board, live, receipt_total):
    for value in (receipt_total,live.get("total_testcase_count"),board.get("meta",{}).get("total_testcase_count")):
        if type(value) is int and value > 0:
            return value
    return None


def latest_score_evidence(submission, live_board):
    """Resolve a judged score without attributing another receipt's team score to it."""
    score = extract_numeric_score(submission)
    if score is not None:
        return score, "submission"
    if submission.get("status") != "Pass":
        return None, None
    sid = submission.get("submission_id")
    board_sid = live_board.get("board_submission_id")
    if live_board.get("listed") is True and sid and board_sid:
        if sid == board_sid:
            score = extract_numeric_score({"score": live_board.get("our_score")})
            if score is not None:
                return score, "matching_board"
    replay = extract_numeric_score(submission.get("timing_score"))
    if replay is not None:
        return replay, "official_timings"
    if live_board.get("listed") is True and sid and board_sid and sid != board_sid:
        return None, "other_submission_ranked"
    return None, "unpublished"


def displayed_score_bound(submission, board_sid):
    bound = submission.get("best_score_bound") or {}
    if (submission.get("status") == "Pass" and submission.get("score") is None and board_sid
            and bound.get("board_submission_id") == board_sid):
        return extract_numeric_score(bound)
    return None


def build_problem_models(
    workspace: Path,
    meta: dict[str, Any],
    hist_idx: dict[str, Any],
    noise_floor: float,
    cb_limit: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    results_dir = workspace / "results"
    boards = load_slim_boards(results_dir / "scoring-evidence" / "board-summary.json")
    from .board_refresh_service import current_board, estimate_rank_for_score
    snapshot, live_boards, scope = current_board(workspace, {p["title"]: p for p in meta["problems"]})
    estimator = None
    receipts_mod = None
    try:
        from ..config import ensure_scheduler_path
        ensure_scheduler_path()
        from scheduler import receipts as receipts_mod
        from scheduler.estimator import ScoreEstimator
        estimator = ScoreEstimator(workspace)
    except Exception:
        estimator = None
        try:
            from ..config import ensure_scheduler_path
            ensure_scheduler_path()
            from scheduler import receipts as receipts_mod
        except Exception:
            receipts_mod = None
    reconciled = read_json(results_dir/"scoring-evidence/board-reconciled.json",{}).get("board",[])
    judge_counts = {p["title"]:next((a["cases_total"] for a in sorted(p.get("attempts",[]),
                    key=lambda a:str(a.get("judge_at") or ""),reverse=True) if a.get("cases_total")),None)
                    for p in reconciled if p.get("title")}
    est_lookup: dict[tuple[str, str], float] = {}
    for q_row in read_jsonl(results_dir / "submit-queue.jsonl"):
        if q_row.get("title") and q_row.get("sha") and q_row.get("estimated_score") is not None:
            est_lookup[(q_row["title"], str(q_row["sha"])[:7])] = float(q_row["estimated_score"])

    problems_out: list[dict[str, Any]] = []
    raw_total = 0.0
    weighted_total = 0.0
    max_weighted = 0
    passing_count = 0

    for p in meta["problems"]:
        title = p["title"]
        diff = int(p.get("difficulty") or DEFAULT_DIFFICULTIES.get(title, 2))
        max_weighted += diff * 100

        snap_row = snapshot.get(title, {})
        cur_score = float(snap_row.get("score") or 0.0)
        status = snap_row.get("status") or "board-unknown"
        rank = snap_row.get("rank")
        ours_pub = [float(x) for x in (snap_row.get("public_times_us") or [])]
        live = live_boards.get(title) or {}
        listed = live.get("listed")

        if status == "Pass" and cur_score > 0:
            passing_count += 1
        raw_total += cur_score
        weighted_total += diff * cur_score

        # Non-stationary tbest(t) decay & Contemporary Equiv Best (Ŝ_best)
        now_dt = utc_now()
        latest_sub = hist_idx["latest_sub_by_prob"].get(title, {})
        latest_score, latest_score_source = latest_score_evidence(latest_sub, live)
        board_id = snap_row.get("submission_id")
        if board_id:
            active_sub = next((h for h in hist_idx["history_by_prob"].get(title, [])
                               if str(h.get("submission_id")) == str(board_id)), {})
        else:
            active_sub = latest_sub if listed is None and snap_row else {}
        active_sha = active_sub.get("sha") or ""
        active_judged = float(active_sub.get("score") or 0)
        active_dt = parse_iso(active_sub.get("at"))
        active_age_days = max(0.0, (now_dt - active_dt).total_seconds() / 86400.0) if active_dt else 0.0

        gamma_p = (cur_score / active_judged) if (cur_score > 0 and active_judged > 0) else 1.0
        gamma_p = min(1.02, max(0.78, gamma_p))
        daily_decay = ((1.0 - gamma_p) / active_age_days) if active_age_days >= 0.5 else 0.0045
        daily_decay = min(0.015, max(0.0, daily_decay))

        raw_peak_sc, raw_peak_sha, raw_peak_at = hist_idx["raw_best_by_prob"].get(title, (cur_score, active_sha, ""))

        # Group historical Pass runs by full SHA (falling back to 7-char prefix) for fallback ATH
        runs_by_sha: dict[str, list[tuple[float, Any, str, str]]] = {}
        for h in hist_idx["history_by_prob"].get(title, []):
            if h.get("status") == "Pass" and (h.get("score") or 0) > 0 and h.get("sha"):
                s_key = h["sha"]
                runs_by_sha.setdefault(s_key, []).append(
                    (float(h["score"]), parse_iso(h.get("at")), h["sha"], str(h.get("submission_id") or ""))
                )

        ledger = None
        if estimator is not None:
            try:
                ledger = estimator.get_problem_ledger(title)
            except Exception:
                ledger = None

        denoised_sigma = 2.70
        denoised_sigma_scope = "constant"
        denoised_se = 0.0
        denoised_mean = 0.0
        denoised_min = 0.0
        denoised_max = 0.0
        denoised_lcb = 0.0
        sample_count = 0
        unreplicated = False
        contemp_peak = 0.0
        contemp_peak_sha = raw_peak_sha
        raw_historical_best = round(raw_peak_sc, 2)

        if ledger is not None and (ledger.historical_best_sha is not None or not runs_by_sha):
            # Single source of truth with scheduler.estimator (four decoupled ATH metrics; no Identity Rule clobber)
            best_score = round(float(ledger.denoised_ath or ledger.contemporary_best_score or 0.0), 2)
            hist_best_sha = ledger.historical_best_sha or raw_peak_sha
            gamma_p = float(ledger.decay_factor_gamma)
            if ledger.active_board_sha and not active_sha:
                active_sha = ledger.active_board_sha
            denoised_sigma = round(float(ledger.denoised_sigma), 3)
            denoised_sigma_scope = str(ledger.denoised_sigma_scope or "constant")
            denoised_se = round(float(ledger.denoised_se), 2)
            denoised_mean = round(float(ledger.denoised_mean), 2)
            denoised_min = round(float(ledger.denoised_min), 2)
            denoised_max = round(float(ledger.denoised_max), 2)
            denoised_lcb = round(float(ledger.denoised_lcb), 2)
            sample_count = int(ledger.sample_count)
            unreplicated = bool(ledger.unreplicated)
            contemp_peak = round(float(ledger.contemp_peak or best_score), 2)
            contemp_peak_sha = ledger.contemp_peak_sha or hist_best_sha
            raw_historical_best = round(float(ledger.raw_historical_best or raw_peak_sc), 2)
        else:
            best_sel = -1e9
            best_equiv = 0.0
            best_equiv_sha = active_sha
            best_draws_fb: list[float] = []
            for s_key, runs in runs_by_sha.items():
                full_s = max((r[2] for r in runs), key=len)
                discounted: list[float] = []
                for r_sc, r_dt, _, r_sid in runs:
                    if board_id and r_sid and str(r_sid) == str(board_id) and cur_score > 0:
                        discounted.append(cur_score)
                    elif active_dt and r_dt and abs((r_dt - active_dt).total_seconds()) <= 86400:
                        discounted.append(r_sc * gamma_p)
                    elif r_dt:
                        age_d = max(0.0, (now_dt - r_dt).total_seconds() / 86400.0)
                        discounted.append(r_sc * max(0.82, 1.0 - daily_decay * age_d))
                    else:
                        discounted.append(r_sc * gamma_p)
                if not discounted:
                    continue
                pk = max(discounted)
                if pk > contemp_peak + 1e-6:
                    contemp_peak = pk
                    contemp_peak_sha = full_s
                n_k = len(discounted)
                cand_equiv = float(statistics.median(discounted)) if n_k >= 3 else (sum(discounted) / n_k)
                se_k = denoised_sigma / math.sqrt(n_k)
                sel_k = cand_equiv - 1.96 * se_k
                if sel_k > best_sel + 1e-6:
                    best_sel = sel_k
                    best_equiv = cand_equiv
                    best_equiv_sha = full_s
                    best_draws_fb = discounted

            if best_draws_fb:
                best_score = round(best_equiv, 2)
                sample_count = len(best_draws_fb)
                unreplicated = sample_count == 1
                denoised_se = round(denoised_sigma / math.sqrt(sample_count), 2)
                denoised_mean = round(sum(best_draws_fb) / sample_count, 2)
                denoised_min = round(min(best_draws_fb), 2)
                denoised_max = round(max(best_draws_fb), 2)
                denoised_lcb = round(best_equiv - 1.96 * denoised_se, 2)
                contemp_peak = round(max(contemp_peak, best_score), 2)
            elif cur_score > 0:
                best_score = round(cur_score, 2)
                sample_count = 1
                unreplicated = True
                denoised_se = round(denoised_sigma, 2)
                denoised_mean = best_score
                denoised_min = best_score
                denoised_max = best_score
                denoised_lcb = round(best_score - 1.96 * denoised_sigma, 2)
                contemp_peak = best_score
                contemp_peak_sha = active_sha
            else:
                best_score = 0.0
            hist_best_sha = best_equiv_sha or raw_peak_sha

        b_info = boards.get(title, {})
        live_tbest = [
            float(v) for v in (live.get("tbest") or [])
            if isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > 0
        ]
        raw_tcs = b_info.get("testcases") or []
        if raw_tcs:
            tcs_raw = [dict(tc) for tc in raw_tcs]
            if live_tbest:
                pub_i = 0
                for tc in tcs_raw:
                    if not tc.get("hidden") and pub_i < len(live_tbest):
                        tc["tbest"] = live_tbest[pub_i]
                        pub_i += 1
        else:
            tcs_raw = [{"tbest": v} for v in live_tbest]
        case_count = judge_case_count(b_info, live, judge_counts.get(title))
        b_rows = b_info.get("rows") or []
        total_teams = live.get("ranking_total") or (b_info.get("meta") or {}).get("total") or len(b_rows) or None
        ldr = b_rows[0] if b_rows else {}
        live_top1 = live.get("frontier_top1")
        leader_score = (
            float(live_top1)
            if isinstance(live_top1, (int, float)) and not isinstance(live_top1, bool) and float(live_top1) > 0
            else float(ldr.get("score") or 0.0)
        )
        leader_nick = ldr.get("nickname") or ""
        leader_times = [float(x) for x in (ldr.get("times") or []) if x is not None]

        # Live rank-tier cutoffs (#1, Top 3, Top 5, Top 10, Top 30, Top 50)
        raw_tiers = live.get("frontier_tiers")
        rank_tiers: list[dict[str, Any]] = []
        if isinstance(raw_tiers, list) and raw_tiers:
            for tier in raw_tiers:
                if isinstance(tier, dict) and isinstance(tier.get("rank"), int) and isinstance(tier.get("score"), (int, float)):
                    rank_tiers.append({"rank": int(tier["rank"]), "score": round(float(tier["score"]), 2)})
            rank_tiers.sort(key=lambda t: t["rank"])
        elif live:
            for rk, key in ((1, "frontier_top1"), (5, "frontier_top5")):
                val = live.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) > 0:
                    rank_tiers.append({"rank": rk, "score": round(float(val), 2)})
        elif isinstance(b_info.get("rank_tiers"), list):
            for tier in b_info["rank_tiers"]:
                if isinstance(tier, dict) and isinstance(tier.get("rank"), int) and isinstance(tier.get("score"), (int, float)):
                    rank_tiers.append({"rank": int(tier["rank"]), "score": round(float(tier["score"]), 2)})
            rank_tiers.sort(key=lambda t: t["rank"])

        frontier_scores = live.get("frontier_scores") if isinstance(live.get("frontier_scores"), list) else (
            None if live else b_info.get("frontier_scores")
        )
        best_estimated_rank = estimate_rank_for_score(
            best_score,
            frontier_scores=frontier_scores,
            rank_tiers=rank_tiers,
            total_teams=total_teams if isinstance(total_teams, int) else None,
            our_score=cur_score if cur_score > 0 else None,
            our_rank=rank if isinstance(rank, int) else None,
        )

        pub_tbest: list[float] = []
        pub_ours_aligned: list[float] = []
        pub_tbest_aligned: list[float] = []
        pub_case_count = 0
        for tc in tcs_raw:
            if tc.get("hidden"):
                continue
            pub_idx = pub_case_count
            pub_case_count += 1
            tb = tc.get("tbest")
            if tb is not None:
                pub_tbest.append(float(tb))
                if pub_idx < len(ours_pub) and ours_pub[pub_idx] > 0:
                    pub_ours_aligned.append(ours_pub[pub_idx])
                    pub_tbest_aligned.append(float(tb))

        def _eff_log15(t_us: float, tb_us: float) -> float:
            if receipts_mod is not None:
                return float(receipts_mod.case_efficiency(t_us, tb_us))
            if t_us <= 0 or tb_us <= 0:
                return 0.0
            return 1.0 / (1.0 + math.log(max(t_us, tb_us) / tb_us) / math.log(1.5))

        eff_total_cases = case_count or len(tcs_raw) or 50
        if receipts_mod is not None and case_count:
            bd = receipts_mod.public_hidden_breakdown(
                cur_score,
                pub_ours_aligned,
                pub_tbest_aligned,
                total_cases=eff_total_cases,
                public_case_count=pub_case_count or len(pub_tbest) or 5,
            )
            pub_ratios = bd["public_r_list"]
            public_pts = bd["public_pts"]
            hidden_pts = bd["hidden_pts"]
            implied_r = bd["implied_hidden_r"]
        else:
            pub_ratios = [_eff_log15(ot, tb) for ot, tb in zip(pub_ours_aligned, pub_tbest_aligned)]
            slot_points = 100.0 / case_count if case_count else None
            public_pts = round(slot_points * sum(pub_ratios), 2) if slot_points and pub_ratios else 0.0
            hidden_pts = round(max(0.0, cur_score - public_pts), 2) if cur_score > 0 else 0.0
            hidden_max = 100.0 - (slot_points or 0.0) * pub_case_count
            implied_r = round(hidden_pts / hidden_max, 4) if slot_points and hidden_max > 0 else 0.0

        all_cases = []
        for i in range(case_count or len(tcs_raw)):
            tc = tcs_raw[i] if i < len(tcs_raw) else {}
            is_hid = bool(tc.get("hidden")) if tc else True
            tb = float(tc["tbest"]) if tc.get("tbest") is not None else None
            ot = ours_pub[i] if i < len(ours_pub) else None
            lt = leader_times[i] if i < len(leader_times) else None
            has_pair = tb is not None and ot is not None and ot > 0
            r_exact = _eff_log15(ot, tb) if has_pair else None
            r = round(r_exact, 4) if r_exact is not None else None
            if has_pair and case_count:
                pts_val = (
                    float(receipts_mod.case_slot_points(ot, tb, total_cases=case_count))
                    if receipts_mod is not None
                    else (100.0 / case_count) * float(r_exact or 0.0)
                )
                case_pts = round(pts_val, 3)
            else:
                case_pts = None
            all_cases.append(
                {
                    "index": i + 1,
                    "case_id": tc.get("id") or f"case-{i+1:02d}",
                    "numeric_id": tc.get("ID"),
                    "is_hidden": is_hid,
                    "tbest_us": round(tb, 4) if tb is not None else None,
                    "ours_us": round(ot, 4) if ot is not None else None,
                    "leader_us": round(lt, 4) if lt is not None else None,
                    "ratio": r,
                    "points": case_pts,
                }
            )

        is_distinct_restore = bool(hist_best_sha and (not active_sha or hist_best_sha[:7] != active_sha[:7]))
        restore_gap = max(0.0, best_score - cur_score) if is_distinct_restore else 0.0
        leader_gap = max(0.0, (leader_score if leader_score > 0 else 70.0) - cur_score)
        exp_step = restore_gap if (cur_score == 0 and best_score > 0) else max(restore_gap, min(12.0, leader_gap * 0.25))
        wspt = round(diff * exp_step, 2)

        if listed is False:
            tag = "TEAM UNRANKED"
        elif snap_row.get("score") is None:
            tag = "BOARD UNKNOWN"
        elif cur_score == 0 and best_score > 0 and status not in ("unranked", "no-submission", "board-unknown"):
            tag = "CRITICAL RESTORE"
        elif cur_score == 0:
            tag = "FIRST PASS"
        elif is_distinct_restore and restore_gap >= max(2.5, noise_floor):
            tag = f"RESTORE +{restore_gap:.1f}"
        elif diff == 3 and leader_gap >= 25:
            tag = "HIGH ROI"
        elif leader_gap >= 25:
            tag = "HEADROOM"
        else:
            tag = "STEADY"

        head_sha, head_age_min, head_subject = read_head_fast(workspace / p["path"])
        repo_dir = workspace / p["path"]
        case_run = None
        if (repo_dir/"reference.py").is_file() and (repo_dir/"main.asc").is_file():
            case_run = case_run_summary(workspace / "results" / title / head_sha, repo_dir)
        cb_trips = hist_idx["pressure_12h"].get(title, 0)
        cb_open = cb_trips >= cb_limit or hist_idx["consec_fail_12h"].get(title, 0) >= 2
        rev_history = [dict(h) for h in reversed(hist_idx["history_by_prob"].get(title, []))]
        for h in rev_history:
            h["display_score"], h["score_source"] = latest_score_evidence(h, live)
            h["score_upper_bound"] = displayed_score_bound(h, live.get("board_submission_id"))
        prob_est_map = {s7: v for (pt, s7), v in est_lookup.items() if pt == title}
        calibration = build_problem_calibration(
            workspace=workspace,
            repo_dir=workspace / p["path"],
            title=title,
            cur_score=cur_score,
            public_pts=public_pts,
            hidden_pts=hidden_pts,
            implied_hidden_r=implied_r,
            history=rev_history,
            est_by_sha7=prob_est_map,
        )

        problems_out.append(
            {
                "title": title,
                "slug": p["slug"],
                "repo_slug": p["repo_slug"],
                "problem_id": p["problem_id"],
                "problem_url": p.get("problem_url") or f"{meta.get('contest_url', device_text('judge_base')).rstrip('/')}/{p.get('slug', title.lower())}",
                "numeric_id": p.get("numeric_id"),
                "difficulty": diff,
                "sdk_version": p.get("sdk_version", "9.1.0"),
                "path": p["path"],
                "status": status,
                "rank": rank,
                "total_teams": total_teams,
                "current_score": round(cur_score, 2),
                "latest_status": latest_sub.get("status"),
                "latest_score": latest_score,
                "latest_score_source": latest_score_source,
                "latest_score_upper_bound": displayed_score_bound(latest_sub, live.get("board_submission_id")),
                "board_submission_id": live.get("board_submission_id"),
                "latest_sha": latest_sub.get("sha"),
                "latest_at": latest_sub.get("at"),
                "board_listed": listed,
                "board_score": live.get("our_score") if listed is not None else snap_row.get("score"),
                "weighted_score": round(diff * cur_score, 2),
                "live_score": round(cur_score, 2),
                "best_score": round(best_score, 2),
                "denoised_ath": round(best_score, 2),
                "denoised_se": denoised_se,
                "denoised_mean": denoised_mean,
                "denoised_min": denoised_min,
                "denoised_max": denoised_max,
                "denoised_sigma": denoised_sigma,
                "denoised_sigma_scope": denoised_sigma_scope,
                "denoised_lcb": denoised_lcb,
                "sample_count": sample_count,
                "unreplicated": unreplicated,
                "contemp_peak": contemp_peak,
                "contemp_peak_sha": contemp_peak_sha,
                "best_estimated_rank": best_estimated_rank,
                "raw_best_score": raw_historical_best,
                "raw_historical_best": raw_historical_best,
                "raw_best_at": raw_peak_at,
                "tbest_decay_gamma": round(gamma_p, 4),
                "active_sha": active_sha,
                "best_sha": hist_best_sha,
                "leader_score": round(leader_score, 2),
                "leader_nickname": leader_nick,
                "rank_tiers": rank_tiers,
                "public_mean_us": round(sum(ours_pub) / len(ours_pub), 2) if ours_pub else None,
                "tbest_mean_us": round(sum(pub_tbest) / len(pub_tbest), 2) if pub_tbest else None,
                "public_pts": public_pts,
                "hidden_pts": hidden_pts,
                "implied_hidden_ratio": implied_r,
                "public_times_us": [round(x, 3) for x in ours_pub],
                "public_tbest_us": [round(x, 3) for x in pub_tbest],
                "leader_times_us": [round(x, 3) for x in leader_times],
                "judge_case_count": case_count,
                "public_ratios": [round(x, 4) for x in pub_ratios],
                "wspt_priority": wspt,
                "critical_restore": tag == "CRITICAL RESTORE",
                "board_advice": tag,
                "wspt_tag": escape_advice(latest_sub.get("status")) if calibration.get("escape_lock") else tag,
                "circuit_open": cb_open,
                "pressure_12h": cb_trips,
                "head_sha": head_sha,
                "case_run": case_run,
                "head_subject": head_subject,
                "head_age_min": head_age_min,
                "calibration": calibration,
                "testcases": all_cases,
                "history": rev_history,
            }
        )

    closing_pot = sum(p["difficulty"] * p["denoised_ath"] for p in problems_out)
    denoised_raw = sum(p["denoised_ath"] for p in problems_out)
    contemp_peak_weighted = sum(p["difficulty"] * p["contemp_peak"] for p in problems_out)
    contemp_peak_raw = sum(p["contemp_peak"] for p in problems_out)
    raw_hist_weighted = sum(p["difficulty"] * p["raw_historical_best"] for p in problems_out)
    raw_hist_raw = sum(p["raw_historical_best"] for p in problems_out)
    se_w_sq = 0.0
    se_r_sq = 0.0
    for p in problems_out:
        n_p = int(p.get("sample_count") or 0)
        sig_p = float(p.get("denoised_sigma") or 0.0)
        if n_p > 0 and sig_p > 0:
            exact_se = sig_p / math.sqrt(n_p)
            se_w_sq += (float(p["difficulty"]) * exact_se) ** 2
            se_r_sq += exact_se ** 2
    valid_maes = [float(p["calibration"]["mae_pts"]) for p in problems_out if p["calibration"].get("mae_pts") is not None]
    contest_summary = {
        **meta,
        "captain_account_id": scope["target"][3] if scope else None,
        "team_name": (scope.get("team_name") or "") if scope else meta.get("team_name", ""),
        "problem_count": len(problems_out),
        "passing_count": passing_count,
        "raw_score": round(raw_total, 2),
        "max_raw_score": len(problems_out) * 100,
        "weighted_score": round(weighted_total, 2),
        "max_weighted_score": max_weighted,
        "closing_potential_weighted": round(closing_pot, 2),
        "denoised_ath_weighted": round(closing_pot, 2),
        "denoised_ath_weighted_se": round(math.sqrt(se_w_sq), 2),
        "denoised_ath_raw": round(denoised_raw, 2),
        "denoised_ath_raw_se": round(math.sqrt(se_r_sq), 2),
        "contemp_peak_weighted": round(contemp_peak_weighted, 2),
        "contemp_peak_raw": round(contemp_peak_raw, 2),
        "raw_historical_best_weighted": round(raw_hist_weighted, 2),
        "raw_historical_best_raw": round(raw_hist_raw, 2),
        "model_mae_pts": round(sum(valid_maes) / len(valid_maes), 2) if valid_maes else None,
    }
    # Contest-wide team ranking (public board), non-blocking cache read + background refresh every 30s or on score change.
    try:
        from . import ranking_service

        rk = ranking_service.team_ranking(workspace, allow_fetch=False)
        contest_summary.update(ranking_service.summary_fields(rk))
        stale = (rk is None) or (ranking_service._age_sec(rk) > ranking_service.CACHE_TTL_SEC)
        score_shifted = bool(rk is not None and abs(round(weighted_total, 2) - float(rk.get("score") or 0.0)) >= 0.5)
        if stale or score_shifted:
            ranking_service.refresh_async(workspace, force=False)
    except Exception:
        import os
        if os.environ.get("OPSB_RANKING_DEBUG"):
            import traceback
            traceback.print_exc()
    return problems_out, contest_summary
