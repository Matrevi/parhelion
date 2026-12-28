"""Reconcile: judge history is the only truth for board scores."""
from __future__ import annotations

import pathlib
import sys
import unittest

CLI_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from opsb_core.services.submit_reconcile import build_boards, prune_queue  # noqa: E402


class ReconcileTests(unittest.TestCase):
    def test_board_uses_judge_history_and_flags_virtual_rows(self) -> None:
        problems = [{"title": "OpA"}, {"title": "OpB"}]
        histories = {
            "OpA": [
                {"_id": "s1", "status": "Wrong Answer", "score": 0, "create_time": "t1"},
                {"_id": "s2", "status": "Pass", "score": 26.8, "create_time": "t2"},
            ],
            "OpB": [],
        }
        receipts = {"s2": {"title": "OpA", "sha": "abc1234", "account_id": "primary"}}
        board, virtual = build_boards(problems, histories, receipts)
        self.assertEqual(len(board), 1)
        row = board[0]
        self.assertTrue(row["passed"])
        self.assertEqual(row["best_submission_id"], "s2")
        self.assertEqual(row["best_sha"], "abc1234")
        self.assertEqual(virtual[0]["title"], "OpB")

    def test_prune_keeps_one_head_sha_row_per_problem(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            (ws / "results").mkdir()
            rows = [
                {"title": "OpA", "sha": "old1111"},
                {"title": "OpA", "sha": "head222"},
                {"title": "OpA", "sha": "head222"},
                {"title": "OpB", "sha": "head333"},
            ]
            (ws / "results" / "submit-queue.jsonl").write_text(
                "".join(__import__("json").dumps(r) + "\n" for r in rows), encoding="utf-8"
            )
            res = prune_queue(ws, {"OpA": "head222aaaa", "OpB": "head333bbbb"})
            self.assertEqual(res["before"], 4)
            self.assertEqual(len(res["kept"]), 2)
            self.assertEqual({r["title"] for r in res["kept"]}, {"OpA", "OpB"})

    def test_run_caches_ranking_pages_once_per_problem(self) -> None:
        import json
        import tempfile
        import types
        from unittest import mock
        from opsb_core.services import submit_reconcile

        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            (ws / "results").mkdir()
            (ws / "opsb.workspace.json").write_text(
                json.dumps({"problems": [{"title": "OpA", "problem_id": "pid-a", "path": "OpA"}]}),
                encoding="utf-8",
            )
            ranking_calls: list[int] = []

            class _FakeClient:
                user_id = "u1"
                def load_session(self) -> bool: return True
                def _get_json(self, path: str):
                    if "/submissions/user/" in path:
                        return [
                            {"_id": "s1", "status": "Pass", "create_time": "2026-12-27T10:00:00Z"},
                            {"_id": "s2", "status": "Pass", "create_time": "2026-12-27T10:05:00Z"},
                            {"_id": "s3", "status": "Pass", "create_time": "2026-12-27T10:10:00Z"},
                        ]
                    if "/ranking?page=" in path:
                        pg = int(path.split("page=")[1].split("&")[0])
                        ranking_calls.append(pg)
                        rows = [{"submission_id": "s3", "score": 42.5, "rank": 210}] if pg == 3 else [{"submission_id": f"x{pg}", "score": 90.0 - pg * 15}]
                        return {"pages": 3, "rows": rows}
                    raise AssertionError(path)
                def get_submission(self, sid: str):
                    return {"_id": sid, "status": "Pass", "result": [{"testcase_id": "c1", "testcase_status": "Pass", "time": 8.0, "best_time": 4.0}]}

            fake_mod = types.SimpleNamespace(ICTClient=_FakeClient)
            with mock.patch.dict(sys.modules, {"ict_cli": fake_mod}):
                rep = submit_reconcile.run(ws, dry_run=True)
            self.assertEqual(rep["board"][0]["best_score"], 42.5)
            # Across 3 Pass submissions on a 3-page board, each ranking page is fetched at most once (<=3 calls, not 9!).
            self.assertEqual(len(ranking_calls), len(set(ranking_calls)))
            self.assertLessEqual(len(ranking_calls), 3)


if __name__ == "__main__":
    unittest.main()
