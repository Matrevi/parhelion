"""Unit tests for Wave A P0 fixes (V3-013 & V3-015): _wait_and_fetch_score, sync_error dedup & reconciliation."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = CLI_DIR.parent
for p in (str(CLI_DIR), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from opsb_core.commands.queue_cmd import run_submit  # noqa: E402
from opsb_core.mcp.handlers_bench import tool_submit_gate  # noqa: E402
from opsb_core.services.contest_service import index_submission_history  # noqa: E402
from opsb_core.services.contest_service import displayed_score_bound, latest_score_evidence
from opsb_core.services.judge_score_fetch import reconstruct_timing_score
from opsb_core.services.queue_service import compute_workspace_snapshot  # noqa: E402
from opsb_core.services.submit_runner import _wait_and_fetch_score, spawn_jump_submit  # noqa: E402
from opsb_core.services.sync_reconciler import (  # noqa: E402
    _reconcile_one_candidate,
    collapse_reconciled_outcomes,
    find_unreconciled_sync_errors,
    has_pending_sync_error_for_commit,
    needs_score_backfill,
    reconcile_sync_errors,
)
from scheduler.estimator import ScoreEstimator  # noqa: E402


def test_replay_uses_all_case_ids_and_checks_the_scoring_rule():
    rule = {"_id": "p", "score_mode": 1, "judge_revision": 0, "use_baseline": False,
            "ranking_submission_mode": "best", "testcases": [{"testcase_id": {"_id": "a"}}, {"testcase_id": "b"}]}
    times = [{"testcase_id": "b", "time": 3, "testcase_status": "Pass"},
             {"testcase_id": "a", "time": 1, "testcase_status": "Pass"}]
    detail = {"problem_id": "p", "valid": True, "status": "Pass", "result": times, "judge_revision": 0}
    cases = [{"_id": "a", "type": "default", "tbest": 1}, {"_id": "b", "type": "default", "tbest": 2}]
    ranked = {"score": 75, "status": "Pass", "result": list(reversed(times))}
    ranking = {"total_testcase_count": 2, "testcases": cases, "rows": [ranked]}
    assert reconstruct_timing_score(detail, rule, ranking)["score"] == 75
    zero = {"testcase_id": "c", "testcase_status": "Pass", "time": None, "score": 0}
    full = {**rule, "testcases": [*rule["testcases"], "c"]}
    counted = {**ranking, "testcases": [*cases, {"_id": "c", "type": "default", "tbest": None}],
               "total_testcase_count": 3, "rows": [{**ranked, "score": 50, "result": [*times, zero]}]}
    assert reconstruct_timing_score({**detail, "result": [*times, zero]}, full, counted)["score"] == 50
    assert reconstruct_timing_score({**detail, "result": [*times, {**zero, "time": 2}]}, full, counted) is None
    for changes in ({"result": times[:1]}, {"result": [times[0]] * 2}, {"public_only": True},
                    {"judge_revision": 1}, {"result": [times[0], {**times[1], "time": float("nan")}]},
                    {"status": "Judging"}):
        assert reconstruct_timing_score({**detail, **changes}, rule, ranking) is None
    for changes in ({"score_mode": 2}, {"use_baseline": True}, {"ranking_testcase_count": 1}):
        assert reconstruct_timing_score(detail, {**rule, **changes}, ranking) is None
    # 4.3 P22: the board mode no longer gates the replay, because the formula never depended on it.
    # `judge.reconstruct_latest=false` restores the best-only rule and is pinned right here.
    assert reconstruct_timing_score(detail, {**rule, "ranking_submission_mode": "latest"}, ranking)["score"] == 75
    assert reconstruct_timing_score(detail, {**rule, "ranking_submission_mode": None}, ranking)["score"] == 75
    with mock.patch("opsb_core.services.judge_rules.reconstruct_latest_enabled", lambda cfg=None: False):
        for mode in ("latest", None):
            assert reconstruct_timing_score(detail, {**rule, "ranking_submission_mode": mode}, ranking) is None
        assert reconstruct_timing_score(detail, rule, ranking)["score"] == 75
    assert reconstruct_timing_score(detail, rule, {**ranking, "rows": [{**ranked, "score": 74}]}) is None
    assert reconstruct_timing_score(detail, rule, {**ranking, "testcases": cases[:1]}) is None
    assert reconstruct_timing_score(detail, rule, {**ranking, "testcases": [cases[0], {**cases[1], "hidden": True}]}) is None

    roster = [str(i) for i in range(50)]
    public = [{"_id": k, "type": "default", "tbest": 1} for k in roster[:5]]
    partial = [{"testcase_id": k, "time": 1, "testcase_status": "Pass"} for k in roster[:5]]
    for count in (5, 50):
        payload = {"testcases": public, "total_testcase_count": count,
                   "rows": [{"status": "Pass", "score": 100, "result": partial}]}
        assert reconstruct_timing_score({**detail, "result": partial}, {**rule, "testcases": roster}, payload) is None


def test_replay_follows_submission_identity_and_preserves_official_zero():
    submission = {"status": "Pass", "submission_id": "new", "timing_score": {"score": 36.93},
                  "best_score_bound": {"score": 37.71, "board_submission_id": "old"}}
    board = {"listed": True, "our_score": 37.71, "board_submission_id": "old"}
    assert latest_score_evidence(submission, board) == (36.93, "official_timings")
    assert latest_score_evidence({**submission, "score": 0}, board) == (0, "submission")
    assert latest_score_evidence(submission, {**board, "board_submission_id": "new"}) == (37.71, "matching_board")
    assert displayed_score_bound(submission, "old") == 37.71
    assert displayed_score_bound(submission, "other") is None


@pytest.mark.parametrize("timings", [
    {"timing_score": {"score": 40.0}},
    {"case_results": [{"testcase_id": "a", "time_us": 3.5}]},
    {"public_times_us": [3.5]},
])
def test_superseded_pass_with_timing_evidence_is_settled(timings):
    orig = {"status": "Pass", "score": None, "submission_id": "superseded"}
    bound = {"score": 43.02, "board_submission_id": "team-best"}
    settled = {**orig, **timings, "best_score_bound": bound}
    assert not needs_score_backfill(settled)
    assert find_unreconciled_sync_errors([orig, settled]) == []
    assert needs_score_backfill({**orig, **timings})
    assert needs_score_backfill({**orig, "best_score_bound": bound})
    assert needs_score_backfill({**settled, "best_score_bound": {**bound, "board_submission_id": "superseded"}})


@pytest.mark.parametrize("timing_score", [None, {"score": 40.0}])
def test_superseded_pass_bound_drift_does_not_append(tmp_path, timing_score):
    ws, sha = _make_ws(tmp_path)
    outcome = ws / "results" / "submit-queue-outcome.jsonl"
    orig = {"title": "StridedSliceGrad", "sha": sha, "status": "Pass", "score": None,
            "submission_id": "superseded", "timing_score": timing_score,
            "best_score_bound": {"score": 43.02, "board_submission_id": "team-best"}}
    before = json.dumps(orig) + "\n"
    outcome.write_text(before, encoding="utf-8")
    mtime = outcome.stat().st_mtime_ns

    def fetch(_base, _cookie, path, timeout):
        if path == "/api/submissions/superseded":
            return {"_id": "superseded", "problem_id": "prob-1", "status": "Pass", "valid": True,
                    "user_id": "u1", "judge_revision": 0}
        if "/ranking" in path:
            return {"pages": 1, "rows": [{"user_id": "u1", "submission_id": "team-best", "score": 43.0}]}
        assert path == "/api/problems/prob-1"
        return {"_id": "prob-1", "ranking_submission_mode": "best", "judge_revision": 0}

    module = "opsb_core.services.sync_reconciler"
    with mock.patch(f"{module}.resolve_sessions_for_account", return_value=[("judge", "cookie", "u1")]), \
            mock.patch(f"{module}._fetch_json", side_effect=fetch) as request:
        assert _reconcile_one_candidate(ws, outcome, outcome.with_suffix(".lock"), orig,
                                        force=True, ttl_sec=60, request_timeout=5) is None
    request.assert_any_call("judge", "cookie", "/api/problems/prob-1", timeout=5)
    assert outcome.read_text(encoding="utf-8") == before
    assert outcome.stat().st_mtime_ns == mtime


def _make_ws(tmp_path: Path) -> tuple[Path, str]:
    ws = tmp_path / "ws"
    op_dir = ws / "bench" / "StridedSliceGrad"
    (op_dir / "op_host").mkdir(parents=True)
    (op_dir / "op_kernel").mkdir(parents=True)
    (op_dir / "op_kernel" / "k.cpp").write_text("// ok\n", encoding="utf-8")
    (ws / "results" / "scoring-evidence").mkdir(parents=True)
    (ws / "bench" / "problems.json").write_text(
        json.dumps([
            {
                "title": "StridedSliceGrad",
                "slug": "stridedslicegrad",
                "problem_id": "prob-1",
                "difficulty": 3,
                "path": "bench/StridedSliceGrad",
            }
        ]),
        encoding="utf-8",
    )
    (ws / "results" / "score-snapshot.json").write_text(
        json.dumps({"StridedSliceGrad": {"score": 71.57, "status": "Pass", "rank": 5, "submission_id": "old-sid", "public_times_us": [5.0] * 5}}),
        encoding="utf-8",
    )
    (ws / "results" / "submit-queue.jsonl").write_text("", encoding="utf-8")
    (ws / "results" / "submit-queue-outcome.jsonl").write_text("", encoding="utf-8")

    subprocess.run(["git", "-C", str(op_dir), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(op_dir), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(op_dir), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(op_dir), "add", "."], check=True)
    subprocess.run(["git", "-C", str(op_dir), "commit", "-q", "-m", "init"], check=True)
    sha = subprocess.run(["git", "-C", str(op_dir), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

    val_dir = ws / "results" / "StridedSliceGrad" / sha
    val_dir.mkdir(parents=True)
    (val_dir / "result.json").write_text(json.dumps({"exit_code": 0, "sha": sha}), encoding="utf-8")
    (val_dir / "validation.log").write_text("EXTENDED_PASSED 40 cases\nEXTENDED_RC=0\n", encoding="utf-8")
    return ws, sha


@pytest.fixture()
def iso_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    p_home = tmp_path / "parhelion_home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("PARHELION_HOME", str(p_home))
    monkeypatch.setenv("OPSB_PYTHON", sys.executable)
    return p_home


@pytest.fixture()
def receipt_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fixtures date their receipts 2026-11-23; keep "now" inside the reconciler's 72 h window."""
    import datetime

    from opsb_core.services import sync_reconciler
    frozen = datetime.datetime(2026, 11, 23, 12, 0, tzinfo=datetime.timezone.utc)
    monkeypatch.setattr(sync_reconciler, "utc_now", lambda: frozen)


def _write_fake_ict_module(tmp_path: Path, *, ranking_ok: bool = True) -> Path:
    judge_dir = tmp_path / "fake_judge"
    judge_dir.mkdir(parents=True, exist_ok=True)
    ranking_body = (
        "class _Resp:\n"
        "    status_code = 200\n"
        "    def json(self):\n"
        "        return {'pages': 1, 'rows': [{'user_id': 'u1', 'submission_id': 'sid-123', 'score': 76.16, 'rank': 4}]}\n"
        if ranking_ok
        else
        "class _Resp:\n"
        "    status_code = 500\n"
        "    def json(self):\n"
        "        raise ValueError('boom')\n"
    )
    (judge_dir / "ict_cli.py").write_text(
        "class _Sess:\n"
        "    def get(self, url, params=None, timeout=20):\n"
        f"        return _Resp()\n"
        f"{ranking_body}"
        "class ICTClient:\n"
        "    BASE_URL = 'https://judge.invalid'\n"
        "    def __init__(self, session_file=None):\n"
        "        self.user_id = 'u1'\n"
        "        self.session = _Sess()\n"
        "    def load_session(self):\n"
        "        return True\n"
        "    def get_submission(self, sid):\n"
        "        return {'status': 'Pass', 'result': [{'time': 3.5, 'best_time': 3.2}]}\n",
        encoding="utf-8",
    )
    return judge_dir


def test_wait_and_fetch_score_defines_root_and_survives_ranking_failure(iso_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, _ = _make_ws(tmp_path)
    monkeypatch.setattr("opsb_core.services.submit_runner.resolve_python_exe", lambda _w: sys.executable)

    # 1. Ranking succeeds -> updates score-snapshot.json and returns score
    judge_ok = _write_fake_ict_module(tmp_path / "ok", ranking_ok=True)
    with mock.patch("opsb_core.config.SUPERVISOR_ROOT", tmp_path / "none"):
        # Point fallback workspace/skills/problem-submit/scripts to fake_judge
        skill_scripts = ws / "skills" / "problem-submit" / "scripts"
        skill_scripts.mkdir(parents=True)
        (skill_scripts / "ict_cli.py").write_text((judge_ok / "ict_cli.py").read_text(encoding="utf-8"), encoding="utf-8")
        status, score, pub_times, pub_tbest = _wait_and_fetch_score(ws, "StridedSliceGrad", "sid-123")
        assert status == "Pass"
        assert score == 76.16
        assert pub_times == [3.5]
        assert pub_tbest == [3.2]
        snap = json.loads((ws / "results" / "score-snapshot.json").read_text(encoding="utf-8"))
        assert snap["StridedSliceGrad"]["score"] == 76.16
        assert snap["StridedSliceGrad"]["submission_id"] == "sid-123"

    # 2. Ranking fails -> non-fatal! Still returns status='Pass', score=None, pub_times, pub_tbest
    judge_fail = _write_fake_ict_module(tmp_path / "fail", ranking_ok=False)
    (skill_scripts / "ict_cli.py").write_text((judge_fail / "ict_cli.py").read_text(encoding="utf-8"), encoding="utf-8")
    with mock.patch("opsb_core.config.SUPERVISOR_ROOT", tmp_path / "none"):
        status2, score2, pub_times2, pub_tbest2 = _wait_and_fetch_score(ws, "StridedSliceGrad", "sid-124")
        assert status2 == "Pass"
        assert score2 is None
        assert pub_times2 == [3.5]
        assert pub_tbest2 == [3.2]


def test_sync_error_dedup_across_jump_submit_cli_and_mcp(iso_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, sha = _make_ws(tmp_path)
    monkeypatch.setenv("OPSB_DISABLE_SYNC_RECONCILE", "1")
    out_path = ws / "results" / "submit-queue-outcome.jsonl"
    out_path.write_text(
        json.dumps({
            "title": "StridedSliceGrad",
            "sha": sha,
            "note": "mean ~ 76.5",
            "queued_at": "2026-11-23T08:40:11+00:00",
            "finished_at": "2026-11-23T08:48:27+00:00",
            "submitted_at": "2026-11-23T08:40:13+00:00",
            "status": "sync_error",
            "submission_id": "sid-sync-1",
            "account_id": "primary",
        }) + "\n",
        encoding="utf-8",
    )

    # 1. spawn_jump_submit blocks duplicate when force=False
    with mock.patch("opsb_core.services.submit_runner.compute_account_slots", return_value=[{"id": "primary", "label": "主账号", "enabled": True, "logged_in": True, "phase": "idle", "cooldown_remaining_sec": 0, "used_today": 1, "daily_limit": 50, "remaining_today": 49, "quota_exhausted": False}]):
        res = spawn_jump_submit(CLI_DIR / "opsb", ws, "StridedSliceGrad", sha, "retry")
        assert res["ok"] is False
        assert res["duplicate_sync_error"] is True

    # 2. run_submit blocks duplicate (exit code 4) unless --force
    ns = argparse.Namespace(problem="StridedSliceGrad", sha=sha, note="mean ~ 76.5", force=False, workspace=str(ws), json=True, now=False)
    with mock.patch("opsb_core.commands.queue_cmd.invoke_bridge", return_value=None):
        rc = run_submit(ns)
        assert rc == 4

    # 3. MCP tool_submit_gate blocks duplicate when enqueue=True and force=False
    mcp_res = tool_submit_gate(
        {"problem": "StridedSliceGrad", "sha": sha, "note": "mean ~ 76.5", "enqueue": True, "force": False},
        ws,
    )
    assert mcp_res["enqueued"] is False
    assert mcp_res.get("duplicate_sync_error") is True


def test_reconcile_sync_errors_self_heals_outcome_and_snapshot(iso_home: Path, tmp_path: Path, receipt_clock: None) -> None:
    ws, sha = _make_ws(tmp_path)
    sess_dir = iso_home / "sessions"
    sess_dir.mkdir(parents=True)
    (sess_dir / "primary.json").write_text(
        json.dumps({
            "version": 1,
            "base_url": "https://judge.invalid",
            "user_id": "u1",
            "logged_in_at": 9999999999,
            "cookies": [{"name": "sid", "value": "cookie1"}],
        }),
        encoding="utf-8",
    )
    (ws / "results" / "submit-queue.jsonl").write_text(
        json.dumps({"title": "StridedSliceGrad", "sha": sha, "note": "v2", "queued_at": "2026-11-23T08:40:11+00:00", "status": "queued"}) + "\n",
        encoding="utf-8",
    )
    (ws / "results" / "submit-queue-outcome.jsonl").write_text(
        json.dumps({
            "title": "StridedSliceGrad",
            "sha": sha,
            "note": "v2",
            "queued_at": "2026-11-23T08:40:11+00:00",
            "finished_at": "2026-11-23T08:48:27+00:00",
            "submitted_at": "2026-11-23T08:40:13+00:00",
            "status": "sync_error",
            "submission_id": "sid-heal-1",
            "account_id": "primary",
            "detail": "poll error: NameError",
        }) + "\n",
        encoding="utf-8",
    )

    def _fake_fetch(_base: str, _cookie: str, path: str, timeout: float = 5.0):
        if path == "/api/submissions/sid-heal-1":
            return {"status": "Pass", "result": [{"time": 3.4, "best_time": 3.1}]}
        if "/ranking" in path:
            return {"pages": 1, "rows": [{"user_id": "u1", "submission_id": "sid-heal-1", "score": 76.88, "rank": 3}]}
        raise AssertionError(path)

    with mock.patch("opsb_core.services.sync_reconciler._fetch_json", side_effect=_fake_fetch):
        reconciled = reconcile_sync_errors(ws, force=True)

    assert len(reconciled) == 1
    assert reconciled[0]["status"] == "Pass"
    assert reconciled[0]["score"] == 76.88
    assert reconciled[0]["reconciled_from"] == "sync_error"

    # Snapshot updated
    snap_disk = json.loads((ws / "results" / "score-snapshot.json").read_text(encoding="utf-8"))
    assert snap_disk["StridedSliceGrad"]["score"] == 76.88
    assert snap_disk["StridedSliceGrad"]["submission_id"] == "sid-heal-1"

    # Collapsed readers see 1 Pass row, 0 sync_errors, and dedup no longer blocks
    raw_rows = [json.loads(l) for l in (ws / "results" / "submit-queue-outcome.jsonl").read_text().splitlines() if l.strip()]
    assert len(raw_rows) == 2
    assert len(collapse_reconciled_outcomes(raw_rows)) == 1
    assert find_unreconciled_sync_errors(raw_rows) == []
    assert has_pending_sync_error_for_commit(raw_rows, "StridedSliceGrad", sha) is None

    hist = index_submission_history(ws)
    assert len(hist["outcome_rows"]) == 1
    assert hist["outcome_rows"][0]["status"] == "Pass"

    est = ScoreEstimator(ws)
    assert len(est.outcomes) == 1
    assert est.outcomes[0]["status"] == "Pass"

    full_snap = compute_workspace_snapshot(ws, {"scheduler": {}})
    done_items = [x for x in full_snap["submission_queue"] if x["kind"] == "completed"]
    assert len(done_items) == 1
    assert done_items[0]["raw_status"] == "Pass"
    assert done_items[0]["actual_score"] == 76.88


def test_reconciled_wrong_answer_records_the_failing_case(iso_home: Path, tmp_path: Path, receipt_clock: None) -> None:
    """4.1 #8: every reconciled verdict carries the canonical receipt fields, WA included."""
    ws, sha = _make_ws(tmp_path)
    sess_dir = iso_home / "sessions"
    sess_dir.mkdir(parents=True)
    (sess_dir / "primary.json").write_text(json.dumps({
        "version": 1, "base_url": "https://judge.invalid", "user_id": "u1", "logged_in_at": 9999999999,
        "cookies": [{"name": "sid", "value": "cookie1"}]}), encoding="utf-8")
    (ws / "results" / "submit-queue-outcome.jsonl").write_text(json.dumps({
        "title": "StridedSliceGrad", "sha": sha, "queued_at": "2026-11-23T08:40:11+00:00",
        "finished_at": "2026-11-23T08:48:27+00:00", "submitted_at": "2026-11-23T08:40:13+00:00",
        "status": "sync_error", "submission_id": "sid-wa-1", "account_id": "primary",
        "detail": "poll error: NameError"}) + "\n", encoding="utf-8")
    detail = {"status": "Wrong Answer", "result": [
        {"testcase_id": "t1", "testcase_status": "Pass", "time": 3.4, "best_time": 3.1},
        {"testcase_id": "t2", "testcase_status": "Wrong Answer", "time": None}]}

    def _fake_fetch(_base: str, _cookie: str, path: str, timeout: float = 5.0):
        if path == "/api/submissions/sid-wa-1":
            return detail
        raise AssertionError(path)

    with mock.patch("opsb_core.services.sync_reconciler._fetch_json", side_effect=_fake_fetch), \
            mock.patch("scheduler.wa_repro.ingest", return_value=None) as ingest:
        reconciled = reconcile_sync_errors(ws, force=True)
    assert len(reconciled) == 1
    # 4.1 #6: the appended WA verdict is handed to the reproducer planner once.
    assert ingest.call_count == 1 and ingest.call_args.args[1]["submission_id"] == "sid-wa-1"
    rows = [json.loads(line) for line in (ws / "results" / "submit-queue-outcome.jsonl").read_text().splitlines()]
    row = collapse_reconciled_outcomes(rows)[0]
    assert row["status"] == "Wrong Answer" and row["score"] == 0 and row["official_score"] == 0.0
    assert row["receipt_schema"] == 1 and row["beat_board"] is False
    assert [(c["testcase_id"], c["status"]) for c in row["case_results"]] == [("t1", "Pass"), ("t2", "Wrong Answer")]
    assert row["time_by_case"] == {"t1": 3.4, "t2": None} and row["tbest_by_case"] == {"t1": 3.1, "t2": None}


def test_score_guided_deep_page_scan_and_429_resilience() -> None:
    import urllib.error
    from opsb_core.services.judge_score_fetch import (
        RankingPageFetchError,
        estimate_public_score_hint,
        fetch_json_with_cookie,
        scan_ranking_for_sid_and_team,
        scan_ranking_pages,
    )

    # Build a 10-page descending leaderboard (1000 teams, scores 95 -> 5).
    def _make_board(team_aggregated: bool = True) -> dict[int, dict]:
        board = {}
        for page in range(1, 11):
            rows = []
            for i in range(100):
                rank = (page - 1) * 100 + i + 1
                sc = round(max(1.0, 95.0 - rank * 0.095), 2)
                row = {"rank": rank, "score": sc, "user_id": f"other-{rank}", "submission_id": f"sid-other-{rank}"}
                if rank == 651:
                    row = {
                        "rank": 651,
                        "score": 28.5,
                        "user_id": "u-team-2",
                        "submission_id": "sid-low-651",
                        **({"team": {"_id": "tid-1", "team_name": "TeamX"}} if team_aggregated else {}),
                    }
                elif not team_aggregated and rank == 140:
                    row = {"rank": 140, "score": 81.7, "user_id": "u-team-1", "submission_id": "sid-high-140"}
                rows.append(row)
            board[page] = {"pages": 10, "total": 1000, "rows": rows}
        return board

    # 1. Public score hint estimates close to 28.5 and jumps to page 7 in <= 4 calls (zero extra calls for team-aggregated).
    hint = estimate_public_score_hint({
        "status": "Pass",
        "result": [{"time": 12.0, "best_time": 4.0}, {"time": 11.5, "best_time": 4.0}],
    })
    assert hint is not None and 20.0 <= hint <= 35.0

    board_team = _make_board(team_aggregated=True)
    calls: list[int] = []
    sleeps: list[float] = []
    p7_hits = {"n": 0}

    def _fetch_team(page: int) -> dict:
        calls.append(page)
        if page == 7 and p7_hits["n"] < 2:
            p7_hits["n"] += 1
            raise RankingPageFetchError(429, "HTTP 429 Too Many Requests")
        return board_team[page]

    sid_row, team_row = scan_ranking_for_sid_and_team(
        _fetch_team,
        "sid-low-651",
        {"u-team-1", "u-team-2"},
        team_name="TeamX",
        score_hint=hint,
        sleep_fn=sleeps.append,
    )
    assert sid_row is not None and sid_row["score"] == 28.5 and sid_row["rank"] == 651
    assert team_row is sid_row
    # Only a handful of distinct pages fetched (interpolation jump), plus 2 retries on page 7's 429s.
    assert len(set(calls)) <= 4
    assert len(sleeps) == 2

    # 2. Multi-user individual contest: jumping straight to page 7 STILL checks earlier pages for higher-scoring teammate.
    board_indiv = _make_board(team_aggregated=False)
    indiv_calls: list[int] = []

    def _fetch_indiv(page: int) -> dict:
        indiv_calls.append(page)
        return board_indiv[page]

    sid_row2, team_row2 = scan_ranking_for_sid_and_team(
        _fetch_indiv,
        "sid-low-651",
        {"u-team-1", "u-team-2"},
        score_hint=hint,
        sleep_fn=lambda _: None,
    )
    assert sid_row2 is not None and sid_row2["submission_id"] == "sid-low-651"
    assert team_row2 is not None and team_row2["submission_id"] == "sid-high-140" and team_row2["score"] == 81.7
    # Stopped scanning earlier pages as soon as page 2 hit the higher-scoring teammate!
    assert 3 not in indiv_calls or indiv_calls.index(2) < len(indiv_calls)

    # 3. Single intermediate page permanent failure MUST NOT abort scan of later pages (rank 651 on page 7).
    def _fetch_broken_p4(page: int) -> dict:
        if page == 4:
            raise RankingPageFetchError(500, "boom on page 4")
        return board_team[page]

    found = scan_ranking_pages(_fetch_broken_p4, "sid-low-651", sleep_fn=lambda _: None)
    assert found is not None and found["score"] == 28.5

    # 4. fetch_json_with_cookie retries HTTP 429 and fails fast on HTTP 422.
    seq = {"n": 0}
    cookie_sleeps: list[float] = []

    class _FakeResp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"ok": true}'

    def _urlopen_429(req, timeout=10.0):
        seq["n"] += 1
        if seq["n"] <= 2:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
        return _FakeResp()

    with mock.patch("urllib.request.urlopen", side_effect=_urlopen_429):
        assert fetch_json_with_cookie("https://judge.invalid", "sid=1", "/api/x", sleep_fn=cookie_sleeps.append) == {"ok": True}
    assert len(cookie_sleeps) == 2

    sleeps_422: list[float] = []
    with mock.patch(
        "urllib.request.urlopen",
        side_effect=urllib.error.HTTPError("https://judge.invalid/api/x", 422, "Unprocessable", {}, None),
    ):
        with pytest.raises(urllib.error.HTTPError) as ei:
            fetch_json_with_cookie("https://judge.invalid", "sid=1", "/api/x", sleep_fn=sleeps_422.append)
        assert ei.value.code == 422
    assert sleeps_422 == []


def test_wait_and_fetch_score_handles_deep_page_429(iso_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, _ = _make_ws(tmp_path)
    monkeypatch.setattr("opsb_core.services.submit_runner.resolve_python_exe", lambda _w: sys.executable)
    skill_scripts = ws / "skills" / "problem-submit" / "scripts"
    skill_scripts.mkdir(parents=True)
    counter = tmp_path / "p7_429.txt"
    (skill_scripts / "ict_cli.py").write_text(
        "from pathlib import Path\n"
        f"COUNTER = Path({str(counter)!r})\n"
        "class _Resp:\n"
        "    def __init__(self, status_code, payload=None):\n"
        "        self.status_code = status_code\n"
        "        self.headers = {'Retry-After': '0.01'} if status_code == 429 else {}\n"
        "        self._p = payload or {}\n"
        "    def json(self): return self._p\n"
        "class _Sess:\n"
        "    def get(self, url, params=None, timeout=10):\n"
        "        page = int((params or {}).get('page') or 1)\n"
        "        if page == 7:\n"
        "            n = int(COUNTER.read_text()) if COUNTER.exists() else 0\n"
        "            COUNTER.write_text(str(n + 1))\n"
        "            if n == 0:\n"
        "                return _Resp(429)\n"
        "            return _Resp(200, {'pages': 9, 'total': 815, 'rows': [{'user_id': 'u1', 'submission_id': 'sid-deep-651', 'score': 28.5, 'rank': 651, 'team': {'_id': 't1', 'team_name': 'T'}}]})\n"
        "        top = round(max(5.0, 90.0 - (page - 1) * 9.5), 2)\n"
        "        bot = round(max(1.0, top - 9.0), 2)\n"
        "        return _Resp(200, {'pages': 9, 'total': 815, 'rows': [{'user_id': f'o{page}a', 'submission_id': f'sa{page}', 'score': top, 'rank': (page-1)*100+1}, {'user_id': f'o{page}b', 'submission_id': f'sb{page}', 'score': bot, 'rank': page*100}]})\n"
        "class ICTClient:\n"
        "    BASE_URL = 'https://judge.invalid'\n"
        "    def __init__(self, session_file=None):\n"
        "        self.user_id = 'u1'\n"
        "        self.session = _Sess()\n"
        "    def load_session(self): return True\n"
        "    def get_submission(self, sid):\n"
        "        return {'status': 'Pass', 'result': [{'time': 12.0, 'best_time': 4.0}, {'time': 11.5, 'best_time': 4.0}]}\n",
        encoding="utf-8",
    )
    with mock.patch("opsb_core.config.SUPERVISOR_ROOT", tmp_path / "none"):
        st, sc, _, _ = _wait_and_fetch_score(ws, "StridedSliceGrad", "sid-deep-651", ranking_retry_delays=(0.01,))
    assert st == "Pass"
    assert sc == 28.5
    assert int(counter.read_text()) == 2


def test_deliver_judgements_defers_fresh_unscored_pass_until_backfilled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import datetime
    from opsb_core.agents import manager as mgr_mod

    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OPSB_DISABLE_SYNC_RECONCILE", raising=False)
    ws = tmp_path / "ws"
    journal = ws / "results" / "submit-queue-outcome.jsonl"
    journal.parent.mkdir(parents=True)
    now = datetime.datetime.now(datetime.timezone.utc)
    sub_iso = (now - datetime.timedelta(seconds=110)).isoformat()
    fin_iso = (now - datetime.timedelta(seconds=5)).isoformat()
    row_unscored = {
        "title": "StridedSliceGrad",
        "sha": "a" * 40,
        "submission_id": "sid-fresh-unscored",
        "submitted_at": sub_iso,
        "finished_at": fin_iso,
        "status": "Pass",
        "score": None,
    }
    journal.write_text(json.dumps(row_unscored) + "\n", encoding="utf-8")

    manager = mgr_mod.AgentMeshManager()
    with mock.patch("opsb_core.services.sync_reconciler.reconcile_sync_errors_async") as bg:
        manager.deliver_judgements(ws, 5.0)
        bg.assert_called_once()
    store = manager._store(ws)
    assert store.list_board_messages(scope="StridedSliceGrad", include_global=False, limit=10) == []

    # Once sync_reconciler appends the real score, delivery emits the scored receipt immediately.
    row_scored = {**row_unscored, "score": 28.5, "official_score": 28.5, "reconciled_from": "Pass"}
    with journal.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row_scored) + "\n")
    manager.deliver_judgements(ws, 5.0)
    cards = store.list_board_messages(scope="StridedSliceGrad", include_global=False, limit=10)
    assert len(cards) == 1
    assert cards[0]["meta"]["score"] == 28.5

