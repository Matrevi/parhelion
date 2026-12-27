import Foundation
import XCTest
@testable import Parhelion

final class LeaderboardTests: XCTestCase {
    private let board = Leaderboard(contestId: ContestRoster.contestId, fetchedAt: "2026-12-24T02:00:00Z",
                                    stale: false, rows: [
        .init(rank: 1, team: "First", score: 80, passed: 1, attempts: 2, submissions: 4),
        .init(rank: 2, team: "A B", score: 0, passed: 0, attempts: 1, submissions: 3)
    ])
    private let roster = [
        RosterTeam(school: StandingsList.xju, team: "AB", members: ["甲*丙", "丁*", "戊*"]),
        RosterTeam(school: StandingsList.xju, team: "Other", members: ["乙*", "丙*", "己*"])
    ]
    private let names: [RosterMember] = [
        .init(mask: "甲*丙", name: "甲乙丙", source: .inferred),
        .init(mask: "丁*", name: "丁戊", source: .user),
        .init(mask: "戊*", name: "戊己", source: .masked)
    ]

    func testFilteringDoesNotRenumberOrConflateZeroAndUnranked() {
        let list = StandingsList(board: board, roster: roster, local: ["AB": names])
        XCTAssertEqual(list.linked, 1)
        XCTAssertEqual(list.ranked.first?.school, "")
        XCTAssertEqual(list.xjuTeams.map(\.team), ["A B", "Other"])
        let row = list.xjuTeams[0]
        XCTAssertEqual(row.standing?.rank, 2)
        XCTAssertEqual(row.standing?.score, 0)
        XCTAssertNil(list.unranked.first?.standing)
        XCTAssertTrue(row.matches("新疆", reveal: false))
        XCTAssertTrue(row.matches("  a b ", reveal: false))
        XCTAssertTrue(row.matches("甲乙丙", reveal: true))
        XCTAssertFalse(row.matches("甲乙丙", reveal: false))
        XCTAssertEqual(row.names(reveal: true), "甲乙丙†、丁戊、戊*")
        XCTAssertEqual(row.names(reveal: false), "甲*丙、丁*、戊*")
    }

    func testSubmissionTotalReflectsFiltersAndDistinguishesZeroFromMissing() {
        let list = StandingsList(board: board, roster: roster, local: [:])
        XCTAssertEqual(StandingsList.submissionTotal(for: list.ranked), 7)
        XCTAssertEqual(StandingsList.submissionTotal(for: list.xjuTeams), 3)
        let matches = list.ranked.filter { $0.matches("First", reveal: false) }
        XCTAssertEqual(StandingsList.submissionTotal(for: matches), 4)
        XCTAssertNil(StandingsList.submissionTotal(for: list.unranked))
        XCTAssertNil(StandingsList.submissionTotal(for: []))
        let zero = TeamStanding(team: "Zero", standing: .init(rank: 3, team: "Zero", score: 0,
                                                              passed: 0, attempts: 0, submissions: 0),
                                school: "", members: [])
        XCTAssertEqual(StandingsList.submissionTotal(for: [zero]), 0)
    }

    func testCollisionAndStaleOverlayDoNotAssignNames() {
        let other = RosterTeam(school: "Elsewhere", team: "A B", members: roster[0].members)
        let collision = StandingsList(board: board, roster: roster + [other], local: ["AB": names])
        XCTAssertEqual(collision.linked, 0)
        XCTAssertEqual(collision.ranked[1].members, [])
        let changed = StandingsList(board: board, roster: roster, local: ["AB": names.reversed()])
        XCTAssertFalse(changed.hasLocalNames)
        let different = StandingsList(board: board, roster: [other], local: ["A B": names])
        XCTAssertEqual(different.ranked[1].names(reveal: true), "甲*丙、丁*、戊*")
    }

    func testCLIDecoding() throws {
        let data = Data(#"{"contest_id":"id","fetched_at":"now","stale":true,"rows":[{"team":"one","rank":1,"passed":0,"attempts":null,"score":0,"submissions":1}]}"#.utf8)
        let result = try JSONDecoder().decode(Leaderboard.self, from: data)
        XCTAssertTrue(result.stale)
        XCTAssertEqual(result.rows.first?.team, "one")
        XCTAssertNil(result.rows.first?.attempts)
        XCTAssertEqual(result.rows.first?.submissions, 1)
        XCTAssertNil(result.todaySince)
        XCTAssertEqual(result.rows.first?.todayLabel, "—")
    }

    func testTodayCountsKeepPartialCoverageDistinctFromFullDay() throws {
        let payload = #"""
        {"contest_id":"contest","fetched_at":"now","today_since":"2026-12-23T16:00:10Z","stale":false,"rows":[
            {"team":"a","rank":1,"score":0,"passed":0,"submissions":5,"today":0,"today_kind":"full"},
            {"team":"b","rank":2,"score":0,"passed":0,"submissions":6,"today":0,"today_kind":"observed"},
            {"team":"c","rank":3,"score":0,"passed":0,"submissions":7,"today":3,"today_kind":"receipts"}
        ]}
        """#
        let result = try JSONDecoder().decode(Leaderboard.self, from: Data(payload.utf8))
        XCTAssertEqual(result.rows.map(\.todayLabel), ["0", "+0", "≥3"])
        XCTAssertEqual(Formatters.shortTimestamp(result.todaySince), "12-24 00:00")
    }

    func testRejectsPartialRoster() async {
        await MainActor.run {
            do {
                _ = try HuaweiRoster.parse([["School", "Team", "A*"]])
                XCTFail("Truncated publication must not replace the cached roster")
            } catch {}
        }
    }
}
