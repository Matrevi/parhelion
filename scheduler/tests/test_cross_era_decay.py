"""Regression tests for cross-era tbest(t) discounting and persisted board decay anchors."""
from __future__ import annotations

import datetime
import json
import math
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "cli") not in sys.path:
    sys.path.insert(0, str(ROOT / "cli"))

from opsb_core.services.board_refresh_service import _record_decay_anchors, decay_anchors_path
from scheduler import intent_pricing
from scheduler.estimator import ScoreEstimator, _tbest_shifted_score
from scheduler.gate import SubmissionGate


def _write_json(path: pathlib.Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: pathlib.Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


class CrossEraDecayTests(unittest.TestCase):
    def test_tbest_shifted_score_follows_exact_log1p5_law(self) -> None:
        # Single case: t=6.0, b_old=4.5 -> s_old = 100 / (1 + ln(6/4.5)/ln(1.5))
        # Tighten b_now=4.0 -> s_now = 100 / (1 + ln(6/4.0)/ln(1.5)) = 50.0
        s_old = 100.0 / (1.0 + math.log(6.0 / 4.5) / math.log(1.5))
        shifted = _tbest_shifted_score(s_old, [4.5] * 5, [4.0] * 5)
        self.assertIsNotNone(shifted)
        self.assertAlmostEqual(shifted or 0.0, 50.0, places=4)
        # Never inflates if current_tbest is slightly looser due to measurement noise
        self.assertAlmostEqual(_tbest_shifted_score(75.0, [4.0], [4.2]) or 0.0, 75.0, places=4)

    def test_cross_era_public_tbest_prevents_phantom_best_after_gamma_resets(self) -> None:
        """Reproduces MultilabelMarginLoss: new submission resets gamma_p=1.0, old 11/23 peak must still discount via tbest."""
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            old_sha = "13c554da" + "0" * 32
            today_sha = "a75a6cbb" + "0" * 32
            latest_sha = "5f7d03c9" + "0" * 32
            _write_json(ws / "opsb.workspace.json", {
                "problems": [{"title": "MultilabelMarginLoss", "path": "MultilabelMarginLoss", "difficulty": 2,
                              "slug": "multilabelmarginloss", "repo_slug": "MultilabelMarginLoss",
                              "problem_id": "pid-mml", "ranking_submission_mode": "latest"}]
            })
            _write_jsonl(ws / "results" / "submit-queue-outcome.jsonl", [
                {
                    "title": "MultilabelMarginLoss", "sha": old_sha, "submission_id": "sub-old",
                    "status": "Pass", "score": 75.54,
                    "submitted_at": "2026-11-23T09:52:48+00:00",
                    "public_tbest_us": [4.10, 4.06, 4.35, 4.39, 4.44],
                    "public_times_us": [5.11, 5.14, 5.15, 5.53, 5.67],
                },
                {
                    "title": "MultilabelMarginLoss", "sha": today_sha, "submission_id": "sub-today-1",
                    "status": "Pass", "score": 60.40,
                    "submitted_at": "2026-12-06T04:58:29+00:00",
                    "public_tbest_us": [3.79, 3.70, 3.97, 3.99, 4.05],
                    "public_times_us": [4.78, 4.80, 5.18, 5.11, 5.14],
                },
                {
                    "title": "MultilabelMarginLoss", "sha": latest_sha, "submission_id": "sub-today-2",
                    "status": "Pass", "score": 58.82,
                    "submitted_at": "2026-12-06T06:10:00+00:00",
                    "public_tbest_us": [3.79, 3.70, 3.97, 3.99, 4.05],
                    "public_times_us": [4.88, 4.82, 5.02, 5.14, 5.36],
                },
            ])
            _write_json(ws / "results" / "scoring-evidence" / "live-board-tbest.json", {
                "schema_version": 1,
                "fetched_at": "2026-12-06T06:30:00+00:00",
                "problems": {
                    "MultilabelMarginLoss": {
                        "listed": True, "our_score": 58.82, "our_status": "Pass",
                        "board_submission_id": "sub-today-2",
                        "tbest": [3.79, 3.70, 3.97, 3.99, 4.05],
                        "total_testcase_count": 50,
                        "frontier_top1": 76.35, "frontier_top5": 68.0,
                    }
                },
            })

            est = ScoreEstimator(ws)
            ledger = est.get_problem_ledger("MultilabelMarginLoss")
            self.assertEqual(ledger.decay_factor_gamma, 1.0)
            self.assertEqual(ledger.current_score, 58.82)
            # Without cross-era tbest shift this was 70.92; with it, old 75.54 discounts to ~60.5.
            self.assertLess(ledger.contemporary_best_score, 62.0)
            self.assertGreaterEqual(ledger.contemporary_best_score, 60.0)

            # Restore pricing, circuit breaker, and dashboard contest_service all agree.
            rp = intent_pricing.restore_price(est, ledger, "MultilabelMarginLoss", old_sha, workspace=ws)
            self.assertTrue(rp["applicable"])
            self.assertLess(rp["expected"], 62.0)
            gate = SubmissionGate(ws)
            cb = gate.get_circuit_breaker("MultilabelMarginLoss")
            self.assertEqual(cb.state, "CLOSED")

            from opsb_core.services.contest_service import (
                build_problem_models,
                index_submission_history,
                resolve_workspace_meta,
            )
            models, _ = build_problem_models(ws, resolve_workspace_meta(ws), index_submission_history(ws), 0.5, 6)
            mml = next(m for m in models if m["title"] == "MultilabelMarginLoss")
            self.assertEqual(mml["best_score"], ledger.contemporary_best_score)
            self.assertLess(mml["best_score"], 62.0)
            self.assertEqual(mml["wspt_tag"], "STEADY")

    def test_full_case_exact_rescore_has_no_residual_drift_double_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            old_sha = "a" * 40
            new_sha = "b" * 40
            cases = [f"c{i:02d}" for i in range(20)]
            # Old submission: time=6.0, old_tbest=4.5 -> 58.50 each; new_tbest=4.0 -> 50.00 each
            s_old = round(100.0 / (1.0 + math.log(6.0 / 4.5) / math.log(1.5)), 2)
            _write_json(ws / "opsb.workspace.json", {
                "problems": [{"title": "FullOp", "path": "FullOp", "difficulty": 2, "ranking_submission_mode": "latest"}]
            })
            _write_jsonl(ws / "results" / "submit-queue-outcome.jsonl", [
                {
                    "title": "FullOp", "sha": old_sha, "submission_id": "s1",
                    "status": "Pass", "score": s_old,
                    "submitted_at": "2026-11-20T00:00:00+00:00",
                    "time_by_case": {c: 6.0 for c in cases},
                    "tbest_by_case": {c: 4.5 for c in cases},
                    "tbest_observed_at": "2026-11-20T00:00:00+00:00",
                },
                {
                    "title": "FullOp", "sha": new_sha, "submission_id": "s2",
                    "status": "Pass", "score": 48.0,
                    "submitted_at": "2026-12-06T00:00:00+00:00",
                    "time_by_case": {c: 6.3 for c in cases},
                    "tbest_by_case": {c: 4.0 for c in cases},
                    "tbest_observed_at": "2026-12-06T00:00:00+00:00",
                },
            ])
            _write_json(ws / "results" / "scoring-evidence" / "live-board-tbest.json", {
                "schema_version": 1,
                "fetched_at": "2026-12-06T01:00:00+00:00",
                "problems": {
                    "FullOp": {
                        "listed": True, "our_score": 48.0, "our_status": "Pass",
                        "board_submission_id": "s2",
                        "tbest": [4.0] * 20, "total_testcase_count": 20,
                        "frontier_top1": 80.0, "frontier_top5": 65.0,
                    }
                },
            })
            est = ScoreEstimator(ws)
            ledger = est.get_problem_ledger("FullOp")
            # Exact rescore of old_sha under new tbest=4.0 is 50.00 (not 50.0 - 0.015*384h = 44.24!)
            self.assertAlmostEqual(ledger.contemporary_best_score, 50.0, delta=0.05)

    def test_persisted_decay_anchor_survives_newer_board_overwrite_and_respects_as_of(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            sha_nov = "1" * 40
            sha_nov2 = "2" * 40
            sha_dec = "3" * 40
            _write_json(ws / "opsb.workspace.json", {
                "problems": [{"title": "AnchoredOp", "path": "AnchoredOp", "difficulty": 2,
                              "ranking_submission_mode": "latest"}]
            })
            _write_jsonl(ws / "results" / "submit-queue-outcome.jsonl", [
                {"title": "AnchoredOp", "sha": sha_nov, "submission_id": "sub-nov-1",
                 "status": "Pass", "score": 75.54, "submitted_at": "2026-11-23T09:50:00+00:00"},
                {"title": "AnchoredOp", "sha": sha_nov2, "submission_id": "sub-nov-2",
                 "status": "Pass", "score": 74.09, "submitted_at": "2026-11-23T11:44:00+00:00"},
                {"title": "AnchoredOp", "sha": sha_dec, "submission_id": "sub-dec-1",
                 "status": "Pass", "score": 60.40, "submitted_at": "2026-12-06T05:00:00+00:00"},
            ])
            # Before sha_dec was submitted, board_refresh_service observed sub-nov-2 decayed to 58.60 (gamma=0.7909)
            _record_decay_anchors(
                ws,
                {"AnchoredOp": {"board_submission_id": "sub-nov-2", "our_score": 58.60, "tbest": [3.8] * 5}},
                "2026-12-06T02:11:00+00:00",
            )
            self.assertTrue(decay_anchors_path(ws).is_file())

            # Now live board has been overwritten by sha_dec (60.40, gamma_p=1.0)
            _write_json(ws / "results" / "scoring-evidence" / "live-board-tbest.json", {
                "schema_version": 1,
                "fetched_at": "2026-12-06T05:05:00+00:00",
                "problems": {
                    "AnchoredOp": {
                        "listed": True, "our_score": 60.40, "our_status": "Pass",
                        "board_submission_id": "sub-dec-1",
                        "tbest": [3.8] * 5, "total_testcase_count": 50,
                        "frontier_top1": 76.0, "frontier_top5": 65.0,
                    }
                },
            })

            est = ScoreEstimator(ws)
            # Live ledger: sha_nov (75.54) is discounted by persisted gamma=0.7909 -> ~59.67,
            # so today's sha_dec (60.40) wins cleanly!
            live_ledger = est.get_problem_ledger("AnchoredOp")
            self.assertEqual(live_ledger.historical_best_sha, sha_dec)
            self.assertEqual(live_ledger.contemporary_best_score, 60.40)
            self.assertEqual(live_ledger.true_restore_gain, 0.0)

            # Causality check: replaying as_of 2026-11-24 must NOT leak the 2026-12-06 decay anchor!
            past_ledger = est.get_problem_ledger(
                "AnchoredOp",
                as_of=datetime.datetime(2026, 11, 24, 0, 0, tzinfo=datetime.timezone.utc),
            )
            self.assertEqual(past_ledger.historical_best_sha, sha_nov)
            self.assertGreater(past_ledger.contemporary_best_score, 74.5)


if __name__ == "__main__":
    unittest.main()
