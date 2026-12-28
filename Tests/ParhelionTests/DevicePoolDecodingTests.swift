import XCTest
@testable import Parhelion

final class DevicePoolDecodingTests: XCTestCase {
    func testJudgeAccountSlotDecodesWithOrWithoutKeychainStatus() throws {
        let decoder = JSONDecoder()
        let status: [String: Any] = [
            "id": "teammate-3", "label": "Teammate", "enabled": true, "is_primary": false,
            "logged_in": false, "session_file": "teammate-3.json"
        ]
        let legacy = try decoder.decode(JudgeAccountSlot.self, from: JSONSerialization.data(withJSONObject: status))
        XCTAssertNil(legacy.hasSavedPassword)
        XCTAssertNil(legacy.lastRefreshError)

        let updated = status.merging(
            ["has_saved_password": true, "last_refresh_error": "Sign in manually."], uniquingKeysWith: { _, new in new }
        )
        let current = try decoder.decode(JudgeAccountSlot.self, from: JSONSerialization.data(withJSONObject: updated))
        XCTAssertEqual(current.hasSavedPassword, true)
        XCTAssertEqual(current.lastRefreshError, "Sign in manually.")
    }

    func testHotFramesDecodeWithOrWithoutHostRole() throws {
        let decoder = JSONDecoder()
        let legacy = Data(#"{"host":"device-one","primary":true,"stream_connected":true}"#.utf8)
        let current = Data(#"{"host":"compute-one","host_role":"cpu","primary":false,"stream_connected":true}"#.utf8)
        XCTAssertNil(try decoder.decode(DeviceHostFrame.self, from: legacy).hostRole)
        XCTAssertEqual(try decoder.decode(DeviceHostFrame.self, from: current).hostRole, "cpu")
    }

    func testSSHAndCANNLabDecodeLegacyAndCPUPools() throws {
        let decoder = JSONDecoder()
        let legacy = Data(#"{"active_host":"device-one","hosts":[]}"#.utf8)
        let current = Data("""
        {"active_host":"device-one","cpu_pool":["compute-one"],"hosts":[
          {"alias":"compute-one","hostname":"compute.example.invalid","port":22,"user":"developer",
           "identity_file":"","host_role":"cpu","in_cpu_pool":true}
        ]}
        """.utf8)
        XCTAssertNil(try decoder.decode(SSHHostListResponse.self, from: legacy).cpuPool)
        let decoded = try decoder.decode(SSHHostListResponse.self, from: current)
        XCTAssertEqual(decoded.cpuPool, ["compute-one"])
        XCTAssertEqual(decoded.hosts.first?.hostRole, "cpu")
        XCTAssertEqual(decoded.hosts.first?.inCpuPool, true)

        let status = ["ok": true, "active_host": "device-one", "pool": ["device-one"],
                      "accounts": [], "external_ssh_hosts": [], "polls": []] as [String: Any]
        let legacyStatus = try JSONSerialization.data(withJSONObject: status)
        XCTAssertNil(try decoder.decode(CANNLabStatusResponse.self, from: legacyStatus).cpuPool)
        let currentStatus = try JSONSerialization.data(withJSONObject: status.merging(
            ["cpu_pool": ["compute-one"]], uniquingKeysWith: { _, new in new }
        ))
        XCTAssertEqual(try decoder.decode(CANNLabStatusResponse.self, from: currentStatus).cpuPool, ["compute-one"])
    }

    func testCANNLabPollDecodesWithOrWithoutLiveFields() throws {
        let decoder = JSONDecoder()
        let status: [String: Any] = [
            "id": "poll-1234567890", "account_id": "acct-1", "env_id": "env-1", "env_name": "CANNLab CPU",
            "state": "polling", "attempt": 42, "interval_sec": 1, "max_attempts": 0,
            "timeout_sec": 10800, "auto_connect": true
        ]
        let legacy = try decoder.decode(CANNLabPollJob.self, from: JSONSerialization.data(withJSONObject: status))
        XCTAssertNil(legacy.phase)
        XCTAssertNil(legacy.phaseMessage)
        XCTAssertNil(legacy.envStatus)
        XCTAssertNil(legacy.bootRollbacks)
        XCTAssertNil(legacy.cpuPool)

        let current = status.merging([
            "phase": "booting", "phase_message": "启动已受理，监控开机...", "env_status": "BOOTING",
            "boot_rollbacks": 2, "cpu_pool": true
        ], uniquingKeysWith: { _, new in new })
        let poll = try decoder.decode(CANNLabPollJob.self, from: JSONSerialization.data(withJSONObject: current))
        XCTAssertEqual(poll.phase, "booting")
        XCTAssertEqual(poll.phaseMessage, "启动已受理，监控开机...")
        XCTAssertEqual(poll.envStatus, "BOOTING")
        XCTAssertEqual(poll.bootRollbacks, 2)
        XCTAssertEqual(poll.cpuPool, true)
    }

    func testSimDigestSummaryDecodesStatusAndIncompatFlag() throws {
        let raw = Data("""
        {"summary":{"status":"FAIL","elapsed_sec":14.3,"host":"compute-one","incompat":true},
         "hint":"CPU TmSim incompatibility"}
        """.utf8)
        let digest = try JSONDecoder().decode(TestRunDigest.self, from: raw)
        XCTAssertNil(digest.summary?.passed)
        XCTAssertNil(digest.summary?.total)
        XCTAssertEqual(digest.summary?.status, "FAIL")
        XCTAssertEqual(digest.summary?.host, "compute-one")
        XCTAssertEqual(digest.summary?.incompat, true)
        XCTAssertEqual(digest.hint, "CPU TmSim incompatibility")
    }

    func testCANNLabStatusEqualityIgnoresGeneratedAtTimestamp() throws {
        let decoder = JSONDecoder()
        let base: [String: Any] = [
            "ok": true, "active_host": "npu", "pool": ["npu"],
            "accounts": [], "external_ssh_hosts": [], "polls": [],
            "generated_at": "2026-12-27T10:00:00Z",
        ]
        var later = base
        later["generated_at"] = "2026-12-27T10:00:03Z"
        let first = try decoder.decode(CANNLabStatusResponse.self, from: JSONSerialization.data(withJSONObject: base))
        let second = try decoder.decode(CANNLabStatusResponse.self, from: JSONSerialization.data(withJSONObject: later))
        XCTAssertEqual(first, second)
    }

    func testSubmissionQueueItemDecodesBestScoreWithLegacyFallback() throws {
        let decoder = JSONDecoder()
        let base: [String: Any] = [
            "id": "judge-1", "kind": "completed", "title": "ConcatD", "difficulty": 3,
            "sha": "1234567890abcdef", "short_sha": "1234567", "note": "test",
            "queued_at": "2026-12-27T18:00:00Z", "badge": "PASS ↑", "raw_status": "Pass",
            "current_score": 71.37, "prior_score": 67.15, "actual_score": 72.91,
            "wspt_priority": 10.0,
            "gates": ["safety_ok": true, "noise_ok": true, "circuit_ok": true, "all_pass": true, "delta_expected": 1.0, "wspt_score": 3.0],
            "can_approve": false, "can_skip": false, "can_restore": false,
        ]
        let legacy = try decoder.decode(SubmissionQueueItem.self, from: JSONSerialization.data(withJSONObject: base))
        XCTAssertNil(legacy.bestScore)
        XCTAssertNil(legacy.bestEstimatedRank)

        let updated = base.merging(
            ["best_score": 84.40, "best_estimated_rank": 11, "estimated_score": 85.06],
            uniquingKeysWith: { _, new in new }
        )
        let current = try decoder.decode(SubmissionQueueItem.self, from: JSONSerialization.data(withJSONObject: updated))
        XCTAssertEqual(current.bestScore, 84.40)
        XCTAssertEqual(current.bestEstimatedRank, 11)
        XCTAssertEqual(current.estimatedScore, 85.06)
    }

    func testRankTierPlacementDisplaysNextTargetTierAcrossAllRanges() throws {
        let tiers = [
            RankTierCutoff(rank: 50, score: 76.42),
            RankTierCutoff(rank: 30, score: 79.79),
            RankTierCutoff(rank: 10, score: 84.40),
            RankTierCutoff(rank: 5, score: 85.45),
            RankTierCutoff(rank: 3, score: 86.52),
            RankTierCutoff(rank: 1, score: 90.82),
        ]

        // Already at #1 -> displays #1
        let top1 = try XCTUnwrap(RankTierPlacement.evaluate(score: 91.00, tiers: tiers))
        XCTAssertEqual(top1.reachedRank, 1)
        XCTAssertEqual(top1.displayRank, 1)
        XCTAssertEqual(top1.cutoffScore, 90.82)
        XCTAssertNil(top1.nextRank)
        XCTAssertEqual(top1.pillText(lang: .zh), "90.82 · 第1")
        XCTAssertEqual(top1.pillText(lang: .en), "90.82 · #1")

        // In Top 3 -> next tier is #1
        let top3 = try XCTUnwrap(RankTierPlacement.evaluate(score: 87.00, tiers: tiers))
        XCTAssertEqual(top3.reachedRank, 3)
        XCTAssertEqual(top3.displayRank, 1)
        XCTAssertEqual(top3.cutoffScore, 90.82)
        XCTAssertEqual(top3.nextRank, 1)
        XCTAssertEqual(top3.pillText(lang: .zh), "90.82 · 第1")

        // In Top 5 -> next tier is Top 3
        let top5 = try XCTUnwrap(RankTierPlacement.evaluate(score: 85.45, tiers: tiers))
        XCTAssertEqual(top5.reachedRank, 5)
        XCTAssertEqual(top5.displayRank, 3)
        XCTAssertEqual(top5.cutoffScore, 86.52)
        XCTAssertEqual(top5.pillText(lang: .zh), "86.52 · 前3")

        // In Top 10 -> next tier is Top 5
        let top10 = try XCTUnwrap(RankTierPlacement.evaluate(score: 84.40, tiers: tiers))
        XCTAssertEqual(top10.reachedRank, 10)
        XCTAssertEqual(top10.displayRank, 5)
        XCTAssertEqual(top10.cutoffScore, 85.45)
        XCTAssertEqual(top10.pillText(lang: .zh), "85.45 · 前5")
        XCTAssertEqual(top10.pillText(lang: .zh, isEstimated: true), "~85.45 · 前5")

        // In Top 30 -> next tier is Top 10
        let top30 = try XCTUnwrap(RankTierPlacement.evaluate(score: 83.75, tiers: tiers))
        XCTAssertEqual(top30.reachedRank, 30)
        XCTAssertEqual(top30.displayRank, 10)
        XCTAssertEqual(top30.cutoffScore, 84.40)
        XCTAssertEqual(top30.nextRank, 10)
        XCTAssertEqual(top30.pillText(lang: .zh), "84.40 · 前10")

        // In Top 50 -> next tier is Top 30
        let top50 = try XCTUnwrap(RankTierPlacement.evaluate(score: 77.00, tiers: tiers))
        XCTAssertEqual(top50.reachedRank, 50)
        XCTAssertEqual(top50.displayRank, 30)
        XCTAssertEqual(top50.cutoffScore, 79.79)
        XCTAssertEqual(top50.pillText(lang: .zh), "79.79 · 前30")

        // Below Top 50 -> next tier is Top 50
        let outside = try XCTUnwrap(RankTierPlacement.evaluate(score: 72.91, tiers: tiers))
        XCTAssertNil(outside.reachedRank)
        XCTAssertEqual(outside.displayRank, 50)
        XCTAssertEqual(outside.cutoffScore, 76.42)
        XCTAssertEqual(outside.nextRank, 50)
        XCTAssertEqual(outside.pillText(lang: .zh), "76.42 · 前50")
        XCTAssertEqual(outside.pillText(lang: .en), "76.42 · Top 50")
    }

    func testContestSummaryAndProblemItemDecodeFourMetricAthFieldsWithLegacyFallback() throws {
        let decoder = JSONDecoder()
        let baseContest: [String: Any] = [
            "workspace": "/tmp/ws", "layout": "clean-agents-first", "contest_id": "cid-1",
            "title": "Test Contest", "team_name": "Team", "git_owner": "owner",
            "repo_prefix": "", "npu_ssh_host": "npu", "contest_url": "https://judge.invalid",
            "gitcode_url": "https://gitcode.com/owner", "problem_count": 10, "passing_count": 10,
            "raw_score": 749.94, "max_raw_score": 1000, "weighted_score": 1714.58,
            "max_weighted_score": 2300, "closing_potential_weighted": 1714.33,
        ]
        let legacyContest = try decoder.decode(ContestSummary.self, from: JSONSerialization.data(withJSONObject: baseContest))
        XCTAssertNil(legacyContest.denoisedAthWeighted)
        XCTAssertNil(legacyContest.denoisedAthWeightedSe)
        XCTAssertNil(legacyContest.contempPeakWeighted)

        let updatedContest = baseContest.merging([
            "denoised_ath_weighted": 1714.33, "denoised_ath_weighted_se": 10.56,
            "denoised_ath_raw": 750.36, "denoised_ath_raw_se": 4.50,
            "contemp_peak_weighted": 1747.73, "contemp_peak_raw": 764.14,
            "raw_historical_best_weighted": 1811.48, "raw_historical_best_raw": 794.07,
        ], uniquingKeysWith: { _, new in new })
        let fullContest = try decoder.decode(ContestSummary.self, from: JSONSerialization.data(withJSONObject: updatedContest))
        XCTAssertEqual(fullContest.denoisedAthWeighted, 1714.33)
        XCTAssertEqual(fullContest.denoisedAthWeightedSe, 10.56)
        XCTAssertEqual(fullContest.contempPeakWeighted, 1747.73)
        XCTAssertEqual(fullContest.rawHistoricalBestWeighted, 1811.48)

        let baseProblem: [String: Any] = [
            "title": "PadV3Grad", "slug": "padv3grad", "repo_slug": "PadV3Grad",
            "problem_id": "pid-1", "difficulty": 3, "sdk_version": "9.1.0", "path": "PadV3Grad",
            "status": "Pass", "current_score": 68.57, "weighted_score": 205.71, "best_score": 68.57,
            "best_sha": "30b756cf", "leader_score": 80.0, "leader_nickname": "top1",
            "public_pts": 7.74, "hidden_pts": 60.83, "implied_hidden_ratio": 0.6759,
            "public_times_us": [4.0], "public_tbest_us": [3.5], "leader_times_us": [3.5],
            "public_ratios": [0.752], "wspt_priority": 10.0, "wspt_tag": "STEADY",
            "circuit_open": false, "pressure_12h": 0, "head_sha": "30b756cf", "head_subject": "v58",
            "testcases": [], "history": [],
        ]
        let legacyProb = try decoder.decode(ProblemItem.self, from: JSONSerialization.data(withJSONObject: baseProblem))
        XCTAssertNil(legacyProb.denoisedAth)
        XCTAssertNil(legacyProb.unreplicated)

        let updatedProb = baseProblem.merging([
            "live_score": 68.57, "denoised_ath": 68.57, "denoised_se": 0.83,
            "denoised_mean": 68.24, "denoised_min": 66.06, "denoised_max": 70.08,
            "denoised_sigma": 1.44, "sample_count": 3, "unreplicated": false,
            "contemp_peak": 70.56, "contemp_peak_sha": "88bfb23c", "raw_historical_best": 70.97,
        ], uniquingKeysWith: { _, new in new })
        let fullProb = try decoder.decode(ProblemItem.self, from: JSONSerialization.data(withJSONObject: updatedProb))
        XCTAssertEqual(fullProb.liveScore, 68.57)
        XCTAssertEqual(fullProb.denoisedAth, 68.57)
        XCTAssertEqual(fullProb.denoisedSe, 0.83)
        XCTAssertEqual(fullProb.sampleCount, 3)
        XCTAssertEqual(fullProb.unreplicated, false)
        XCTAssertEqual(fullProb.contempPeak, 70.56)
        XCTAssertEqual(fullProb.rawHistoricalBest, 70.97)
    }
}
