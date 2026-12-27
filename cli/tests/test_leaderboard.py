import json
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from opsb_core.cli_app import main
from opsb_core.services import ranking_service as ranking
from opsb_core.services import leaderboard_daily as daily


def _configure(ws, cid):
    (ws / "opsb.workspace.json").write_text(json.dumps({"contest_id": cid, "team_name": "Home"}))


def test_public_leaderboard_order_and_projection(tmp_path, monkeypatch, capsys):
    cid = "a" * 24
    _configure(tmp_path, cid)
    def stats(name, points, passed, submissions):
        return {"team": {"team_name": name, "private": "hidden"}, "score": points,
                "passCount": passed, "submissionCount": submissions, "attemptCount": 7}
    data = [stats("Last", 0, 0, 50), stats("Home", 0, 1, 50),
            stats("A", 0, 1, 20), stats("B", 0, 1, 20), stats("Top", 1.75, 1, 100)]
    get = Mock(return_value=data)
    monkeypatch.setattr(ranking, "fetch_json_with_cookie", get)
    monkeypatch.setattr(ranking, "_session", Mock(side_effect=AssertionError("unnecessary session")))
    assert main(["ranking", "-w", str(tmp_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"rows", "stale", "fetched_at", "contest_id", "today_since"}
    assert payload["today_since"] == payload["fetched_at"]
    assert [r["team"] for r in payload["rows"]] == ["Top", "A", "B", "Home", "Last"]
    assert payload["rows"][0] == {"rank": 1, "team": "Top", "score": 1.75, "passed": 1,
                                  "attempts": 7, "submissions": 100, "today": 0, "today_kind": "observed"}
    assert not ranking._cache_path(tmp_path).exists()
    assert ranking.contest_leaderboard(tmp_path)["rows"] == payload["rows"]
    get.assert_called_once_with(ranking.device_text("judge_base"), "", f"/api/submissions/contest/{cid}/stats")
    monkeypatch.setattr(ranking, "_get_json", lambda path: data)
    assert ranking.fetch_team_ranking(("public", cid, "Home"))["rank"] == 4


def test_cache_degrades_without_crossing_contests(tmp_path, monkeypatch):
    _configure(tmp_path, "a" * 24)
    get = Mock(return_value=[{"team_name": "Top", "score": 12}])
    monkeypatch.setattr(ranking, "fetch_json_with_cookie", get)
    first = ranking.contest_leaderboard(tmp_path)
    assert not first["stale"] and first["rows"][0]["attempts"] is None
    get.side_effect = TimeoutError()
    assert ranking.contest_leaderboard(tmp_path, force=True) == {**first, "stale": True}
    _configure(tmp_path, "b" * 24)
    with pytest.raises(TimeoutError):
        ranking.contest_leaderboard(tmp_path)


def test_slug_resolution_and_rebinding_while_loading(tmp_path, monkeypatch):
    _configure(tmp_path, "testcontest")
    get = Mock(side_effect=[{"_id": "g"}, [{"name": "testcontest", "_id": "a" * 24}], []])
    monkeypatch.setattr(ranking, "fetch_json_with_cookie", get)
    board = ranking.contest_leaderboard(tmp_path)
    assert board["contest_id"] == "a" * 24 and board["rows"] == []
    _configure(tmp_path, "b" * 24)

    def rebound(*args):
        _configure(tmp_path, "c" * 24)
        return []

    get.side_effect = rebound
    with pytest.raises(ValueError, match="changed"):
        ranking.contest_leaderboard(tmp_path)
    assert ranking.read_json(ranking.workspace_state_dir(tmp_path) / "leaderboard.json") == board


def _snapshot(workspace, stamp, counts, contest="A"):
    board = {"scope": ["public"], "contest_id": contest,
             "rows": [{"team": k, "submissions": v} for k, v in counts]}
    since = daily.annotate(workspace, ["public", contest], board["rows"], "Home", stamp)
    if since:
        board["today_since"] = since
    return board


def test_midnight_delta_is_exact_only_with_a_known_baseline(tmp_path):
    first = datetime.fromisoformat("2026-12-23T15:59:50+00:00")
    _snapshot(tmp_path, first, [("Still", 30), ("Busy", 40)])
    midnight = first + timedelta(seconds=20)
    _snapshot(tmp_path, midnight, [("Busy", 42), ("Still", 30)])
    later = _snapshot(tmp_path, midnight + timedelta(hours=1), [("Still", 33), ("Busy", 45)])
    assert later["today_since"] == midnight.isoformat()
    assert [(row["today"], row["today_kind"]) for row in later["rows"]] == [(3, "full"), (3, "observed")]
    # A late older sample cannot overwrite today's baseline.
    delayed = _snapshot(tmp_path, first, [("Still", 20)])
    assert "today_since" not in delayed
    next_day = _snapshot(tmp_path, midnight + timedelta(days=1), [("Still", 33)])
    assert next_day["rows"][0]["today"] == 0
    assert next_day["rows"][0]["today_kind"] == "full"


def test_missing_ambiguous_and_decreasing_counts_do_not_fabricate_deltas(tmp_path):
    now = datetime.fromisoformat("2026-12-24T02:00:00+00:00")
    _snapshot(tmp_path, now, [("A", 7), ("B", 9), ("B", 3), ("C", 0)])
    after = _snapshot(tmp_path, now + timedelta(hours=1), [("A", 6), ("B", 14), ("Late", 12), ("C", 2)])
    assert [r.get("today") for r in after["rows"]] == [None, None, None, 2]
    other = _snapshot(tmp_path, now + timedelta(hours=2), [("A", 20)], contest="Other")
    assert other["rows"][0]["today"] == 0
    assert other["rows"][0]["today_kind"] == "observed"


def test_receipt_lower_bound_excludes_duplicates_and_non_submissions(tmp_path):
    t = datetime.fromisoformat("2026-12-23T16:01:00+00:00")
    directory = tmp_path / "results" / "Problem" / "Commit"
    directory.mkdir(parents=True)
    receipt = {"submitted_at": t.isoformat(), "submission_id": "one"}
    (directory / "submission-receipt.json").write_text(json.dumps(receipt))
    rows = [receipt, receipt, {**receipt, "submission_id": "two"},
            {**receipt, "submission_id": "future", "submitted_at": (t + timedelta(hours=4)).isoformat()},
            {**receipt, "submission_id": "yesterday", "submitted_at": (t - timedelta(minutes=3)).isoformat()},
            {**receipt, "submission_id": "skipped", "status": "skipped"}]
    (tmp_path / "results" / "submit-queue-outcome.jsonl").write_text("\n".join(map(json.dumps, rows)))
    _snapshot(tmp_path, t, [("Home", 11), ("Away", 30)])
    current = _snapshot(tmp_path, t + timedelta(minutes=2), [("Home", 12), ("Away", 30)])
    assert [(r["today"], r["today_kind"]) for r in current["rows"]] == [(2, "receipts"), (0, "observed")]
    after = _snapshot(tmp_path, t + timedelta(hours=1), [("Home", 15)])
    assert after["rows"][0]["today"] == 4


def test_dashboard_seeds_without_an_extra_request_and_offline_rollover_hides_yesterday(tmp_path, monkeypatch):
    cid = "c" * 24
    _configure(tmp_path, cid)
    get = Mock(return_value=[{"team": {"team_name": "Home"}, "submissionCount": 12}])
    monkeypatch.setattr(ranking, "_get_json", get)
    ranking.team_ranking(tmp_path, force=True)
    assert get.call_count == 1
    get.return_value[0]["submissionCount"] = 15
    monkeypatch.setattr(ranking, "fetch_json_with_cookie", get)
    initial = ranking.contest_leaderboard(tmp_path)
    assert initial["rows"][0]["today"] == 3
    get.side_effect = TimeoutError()
    monkeypatch.setattr(ranking, "beijing_date", lambda stamp=None: "old" if stamp else "new")
    stale = ranking.contest_leaderboard(tmp_path)
    assert stale["stale"] and "today_since" not in stale
    assert "today" not in stale["rows"][0] and stale["rows"][0]["submissions"] == 15
