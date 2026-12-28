"""Unit tests for four-metric Denoised ATH, Identity Rule removal, Winner's Curse fix & log_1.5 consistency."""
from __future__ import annotations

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

from scheduler import receipts
from scheduler.estimator import ScoreEstimator, aggregate_denoised_draws


def _write_json(path: pathlib.Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: pathlib.Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


class DenoisedAthAndFormulaTests(unittest.TestCase):
    def test_aggregate_denoised_draws_n1_n2_n3_plus_and_se(self) -> None:
        # n == 1: keeps raw value, flags unreplicated=True, SE = sigma_p
        s1 = aggregate_denoised_draws([80.98], sigma_p=1.96)
        self.assertEqual(s1["sample_count"], 1)
        self.assertTrue(s1["unreplicated"])
        self.assertAlmostEqual(s1["denoised_ath"], 80.98, places=4)
        self.assertAlmostEqual(s1["se"], 1.96, places=4)

        # n == 2: exact mean, unreplicated=False, SE = sigma_p / sqrt(2)
        s2 = aggregate_denoised_draws([80.66, 77.30], sigma_p=3.54)
        self.assertEqual(s2["sample_count"], 2)
        self.assertFalse(s2["unreplicated"])
        self.assertAlmostEqual(s2["denoised_ath"], 78.98, places=4)
        self.assertAlmostEqual(s2["se"], 3.54 / math.sqrt(2.0), places=4)

        # n >= 3: median (resists extreme green-valley & slow-card outliers), SE = sigma_p / sqrt(n)
        draws = [78.27, 73.97, 72.51, 74.44, 73.13, 74.95]
        s6 = aggregate_denoised_draws(draws, sigma_p=2.36)
        self.assertEqual(s6["sample_count"], 6)
        self.assertFalse(s6["unreplicated"])
        self.assertAlmostEqual(s6["denoised_ath"], 74.205, places=4)
        self.assertAlmostEqual(s6["mean"], sum(draws) / 6.0, places=4)
        self.assertAlmostEqual(s6["min"], 72.51, places=4)
        self.assertAlmostEqual(s6["max"], 78.27, places=4)
        self.assertAlmostEqual(s6["se"], 2.36 / math.sqrt(6.0), places=4)

    def test_identity_rule_removed_live_jitter_does_not_overwrite_denoised_ath(self) -> None:
        """Fix #2: best_sha == active_sha must NOT overwrite multi-draw denoised ATH with single live jitter."""
        from opsb_core.services import contest_service, ranking_service

        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            sha = "a" * 40
            _write_json(ws / "opsb.workspace.json", {
                "problems": [{
                    "title": "JitterOp", "path": "JitterOp", "slug": "jitterop",
                    "repo_slug": "JitterOp", "problem_id": "pid-j", "difficulty": 3,
                    "ranking_submission_mode": "latest",
                }]
            })
            _write_jsonl(ws / "results" / "submit-queue-outcome.jsonl", [
                {"title": "JitterOp", "sha": sha, "submission_id": "s1", "status": "Pass", "score": 78.00,
                 "submitted_at": "2026-12-28T00:00:00Z"},
                {"title": "JitterOp", "sha": sha, "submission_id": "s2", "status": "Pass", "score": 74.20,
                 "submitted_at": "2026-12-28T00:05:00Z"},
                {"title": "JitterOp", "sha": sha, "submission_id": "s3", "status": "Pass", "score": 74.00,
                 "submitted_at": "2026-12-28T00:10:00Z"},
                {"title": "JitterOp", "sha": sha, "submission_id": "s4", "status": "Pass", "score": 71.00,
                 "submitted_at": "2026-12-28T00:15:00Z"},
            ])
            # Slow live roll on active_sha == best_sha: denoised ATH stays median([78, 74.2, 74, 71]) = 74.10
            _write_json(ws / "results" / "scoring-evidence" / "live-board-tbest.json", {
                "schema_version": 1, "fetched_at": "2026-12-28T00:20:00Z",
                "problems": {"JitterOp": {
                    "listed": True, "our_score": 71.00, "our_status": "Pass",
                    "board_submission_id": "s4", "tbest": [4.0] * 5, "total_testcase_count": 50,
                }},
            })
            orig_refresh = ranking_service.refresh_async
            ranking_service.refresh_async = lambda *a, **kw: None
            try:
                est_slow = ScoreEstimator(ws)
                l_slow = est_slow.get_problem_ledger("JitterOp")
                self.assertEqual(l_slow.active_board_sha, sha)
                self.assertEqual(l_slow.historical_best_sha, sha)
                self.assertEqual(l_slow.live_score, 71.00)
                self.assertAlmostEqual(l_slow.denoised_ath, 74.10, delta=0.05)
                self.assertAlmostEqual(l_slow.contemporary_best_score, l_slow.denoised_ath, places=2)
                self.assertAlmostEqual(l_slow.contemp_peak, 78.00, delta=0.05)

                # Lucky live roll (79.50) must NOT clamp denoised_ath up to 79.50 either!
                _write_json(ws / "results" / "scoring-evidence" / "live-board-tbest.json", {
                    "schema_version": 1, "fetched_at": "2026-12-28T00:20:00Z",
                    "problems": {"JitterOp": {
                        "listed": True, "our_score": 79.50, "our_status": "Pass",
                        "board_submission_id": "s4", "tbest": [4.0] * 5, "total_testcase_count": 50,
                    }},
                })
                est_lucky = ScoreEstimator(ws)
                l_lucky = est_lucky.get_problem_ledger("JitterOp")
                # Draws: [78.0, 74.2, 74.0, 79.5] -> median = (74.2 + 78.0)/2 = 76.10, NOT 79.50
                self.assertEqual(l_lucky.live_score, 79.50)
                self.assertAlmostEqual(l_lucky.denoised_ath, 76.10, delta=0.05)
                self.assertAlmostEqual(l_lucky.contemp_peak, 79.50, delta=0.05)

                models, summary = contest_service.build_problem_models(
                    ws, contest_service.resolve_workspace_meta(ws),
                    contest_service.index_submission_history(ws), 1.9, 4,
                )
                m = models[0]
                self.assertEqual(m["live_score"], 79.50)
                self.assertEqual(m["denoised_ath"], l_lucky.denoised_ath)
                self.assertEqual(m["best_score"], l_lucky.denoised_ath)
                self.assertEqual(m["contemp_peak"], l_lucky.contemp_peak)
                self.assertEqual(summary["denoised_ath_weighted"], round(3 * l_lucky.denoised_ath, 2))
            finally:
                ranking_service.refresh_async = orig_refresh

    def test_winners_curse_selection_and_probe_exclusion_and_combined_se(self) -> None:
        """Fix #3: replicated stable SHA beats higher-peak flaky/TLE or n=1 lucky spike SHA; probes excluded."""
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            stable_sha = "1" * 40
            flaky_sha = "2" * 40
            lucky_n1_sha = "3" * 40
            probe_sha = "4" * 40
            op2_sha = "5" * 40
            _write_json(ws / "opsb.workspace.json", {
                "problems": [
                    {"title": "PadOp", "path": "PadOp", "difficulty": 3, "ranking_submission_mode": "latest"},
                    {"title": "SingleOp", "path": "SingleOp", "difficulty": 2, "ranking_submission_mode": "latest"},
                ]
            })
            # Mark probe_sha's submission as intent=probe in submit-queue.jsonl
            _write_jsonl(ws / "results" / "submit-queue.jsonl", [
                {"title": "PadOp", "sha": probe_sha, "intent": "probe", "status": "done", "submission_id": "s-probe"},
            ])
            _write_jsonl(ws / "results" / "submit-queue-outcome.jsonl", [
                # Flaky SHA: high peak 70.97, but 3-draw median 67.67 + 1 TLE
                {"title": "PadOp", "sha": flaky_sha, "submission_id": "f1", "status": "Pass", "score": 70.97,
                 "submitted_at": "2026-12-28T00:00:00Z"},
                {"title": "PadOp", "sha": flaky_sha, "submission_id": "f2", "status": "Pass", "score": 67.65,
                 "submitted_at": "2026-12-28T00:05:00Z"},
                {"title": "PadOp", "sha": flaky_sha, "submission_id": "f3", "status": "Time Limit Exceeded", "score": 0.0,
                 "submitted_at": "2026-12-28T00:10:00Z"},
                {"title": "PadOp", "sha": flaky_sha, "submission_id": "f4", "status": "Pass", "score": 67.67,
                 "submitted_at": "2026-12-28T00:15:00Z"},
                # Unreplicated n=1 noise spike slightly above stable median (69.50 vs 68.57)
                {"title": "PadOp", "sha": lucky_n1_sha, "submission_id": "l1", "status": "Pass", "score": 69.50,
                 "submitted_at": "2026-12-28T00:20:00Z"},
                # Probe receipt with huge spike must be excluded from denoised ATH
                {"title": "PadOp", "sha": probe_sha, "submission_id": "s-probe", "status": "Pass", "score": 89.00,
                 "submitted_at": "2026-12-28T00:22:00Z"},
                # Stable SHA: 3 replicated Pass draws, 0 TLE -> median 68.57
                {"title": "PadOp", "sha": stable_sha, "submission_id": "st1", "status": "Pass", "score": 70.08,
                 "submitted_at": "2026-12-28T00:25:00Z"},
                {"title": "PadOp", "sha": stable_sha, "submission_id": "st2", "status": "Pass", "score": 66.06,
                 "submitted_at": "2026-12-28T00:30:00Z"},
                {"title": "PadOp", "sha": stable_sha, "submission_id": "st3", "status": "Pass", "score": 68.57,
                 "submitted_at": "2026-12-28T00:35:00Z"},
                # Second problem: unreplicated n=1 champion
                {"title": "SingleOp", "sha": op2_sha, "submission_id": "o1", "status": "Pass", "score": 80.00,
                 "submitted_at": "2026-12-28T00:35:00Z"},
            ])
            _write_json(ws / "results" / "scoring-evidence" / "live-board-tbest.json", {
                "schema_version": 1, "fetched_at": "2026-12-28T00:40:00Z",
                "problems": {
                    "PadOp": {"listed": True, "our_score": 68.57, "our_status": "Pass", "board_submission_id": "st3"},
                    "SingleOp": {"listed": True, "our_score": 80.00, "our_status": "Pass", "board_submission_id": "o1"},
                },
            })

            est = ScoreEstimator(ws)
            pad = est.get_problem_ledger("PadOp")
            self.assertEqual(pad.historical_best_sha, stable_sha)
            self.assertAlmostEqual(pad.denoised_ath, 68.57, delta=0.05)
            self.assertAlmostEqual(pad.contemp_peak, 70.97, delta=0.05)
            self.assertEqual(pad.contemp_peak_sha, flaky_sha)
            self.assertEqual(pad.sample_count, 3)
            self.assertFalse(pad.unreplicated)

            single = est.get_problem_ledger("SingleOp")
            self.assertEqual(single.sample_count, 1)
            self.assertTrue(single.unreplicated)

            ath = est.get_contest_ath_summary()
            exp_se_w = math.sqrt(
                (3.0 * pad.denoised_sigma / math.sqrt(3.0)) ** 2
                + (2.0 * single.denoised_sigma / math.sqrt(1.0)) ** 2
            )
            self.assertAlmostEqual(ath["denoised_ath_weighted_se"], round(exp_se_w, 2), places=2)
            self.assertAlmostEqual(ath["denoised_ath_weighted"], round(3 * pad.denoised_ath + 2 * single.denoised_ath, 2), places=2)
            self.assertGreater(ath["contemp_peak_weighted"], ath["denoised_ath_weighted"])

    def test_log15_vs_linear_pub5_hid45_unified_across_modules(self) -> None:
        """Fix #4: receipts, estimator, and contest_service all use official log_1.5 Pub5/Hid45 (not linear 2*tb/t)."""
        from opsb_core.services import contest_service, ranking_service

        tbest = [4.0, 4.0, 4.0, 4.0, 4.0]
        ours = [5.0, 6.0, 4.5, 5.5, 4.0]  # ratio t/tbest = [1.25, 1.5, 1.125, 1.375, 1.0]
        live_score = 75.00

        # Official log_1.5 breakdown vs old linear formula
        bd = receipts.public_hidden_breakdown(live_score, ours, tbest, total_cases=50, public_case_count=5)
        expected_pub = round(sum(2.0 / (1.0 + math.log(max(t, b) / b) / math.log(1.5)) for t, b in zip(ours, tbest)), 2)
        legacy_linear_pub = round(sum(2.0 * min(1.0, b / t) for t, b in zip(ours, tbest)), 2)
        self.assertAlmostEqual(bd["public_pts"], expected_pub, places=2)
        self.assertAlmostEqual(bd["hidden_pts"], round(live_score - expected_pub, 2), places=2)
        # Linear formula overestimates Pub5 by ~+0.9..+1.3 pts on typical ratios!
        self.assertGreater(legacy_linear_pub - bd["public_pts"], 0.7)

        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            sha = "c" * 40
            _write_json(ws / "opsb.workspace.json", {
                "problems": [{
                    "title": "FormulaOp", "path": "FormulaOp", "slug": "formulaop",
                    "repo_slug": "FormulaOp", "problem_id": "pid-f", "difficulty": 2,
                    "ranking_submission_mode": "latest",
                }]
            })
            # Put STALE looser tbest in board-summary.json to verify live-board-tbest.json takes precedence!
            _write_json(ws / "results" / "scoring-evidence" / "board-summary.json", {
                "FormulaOp": {
                    "meta": {"total": 100, "total_testcase_count": 50},
                    "testcases": [{"id": f"c{i}", "hidden": False, "tbest": 5.0} for i in range(5)],
                    "rows": [{"score": 90.0, "nickname": "top1"}],
                }
            })
            _write_json(ws / "results" / "scoring-evidence" / "live-board-tbest.json", {
                "schema_version": 1, "fetched_at": "2026-12-28T01:00:00Z",
                "problems": {"FormulaOp": {
                    "listed": True, "our_score": live_score, "our_status": "Pass",
                    "board_submission_id": "sf1", "tbest": tbest,
                    "our_public_times_us": ours, "total_testcase_count": 50,
                }},
            })
            _write_json(ws / "results" / "score-snapshot.json", {
                "FormulaOp": {
                    "status": "Pass", "score": live_score, "submission_id": "sf1",
                    "public_times_us": ours,
                }
            })
            _write_jsonl(ws / "results" / "submit-queue-outcome.jsonl", [
                {"title": "FormulaOp", "sha": sha, "submission_id": "sf1", "status": "Pass",
                 "score": live_score, "submitted_at": "2026-12-28T00:55:00Z"},
            ])

            est = ScoreEstimator(ws)
            ledger = est.get_problem_ledger("FormulaOp")
            self.assertEqual(ledger.public_score, bd["public_pts"])
            self.assertEqual(ledger.hidden_score, bd["hidden_pts"])

            orig_refresh = ranking_service.refresh_async
            ranking_service.refresh_async = lambda *a, **kw: None
            try:
                models, _ = contest_service.build_problem_models(
                    ws, contest_service.resolve_workspace_meta(ws),
                    contest_service.index_submission_history(ws), 1.9, 4,
                )
            finally:
                ranking_service.refresh_async = orig_refresh

            m = models[0]
            self.assertEqual(m["public_pts"], bd["public_pts"])
            self.assertEqual(m["hidden_pts"], bd["hidden_pts"])
            self.assertEqual(m["public_tbest_us"], tbest)
            self.assertEqual(m["public_ratios"], bd["public_r_list"])
            # Case #2: ours=6.0, tbest=4.0 -> t/tbest=1.5 -> log_1.5 efficiency = 0.5000 (1.000 pts), NOT linear 0.6667!
            self.assertAlmostEqual(m["testcases"][1]["ratio"], 0.5, places=4)
            self.assertAlmostEqual(m["testcases"][1]["points"], 1.0, places=3)


if __name__ == "__main__":
    unittest.main()
