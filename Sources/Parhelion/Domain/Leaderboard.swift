import Foundation

struct Leaderboard: Decodable, Sendable {
    let contestId: String
    let fetchedAt: String
    let stale: Bool
    let rows: [Standing]
    var todaySince: String?

    enum CodingKeys: String, CodingKey {
        case contestId = "contest_id", fetchedAt = "fetched_at", stale, rows
        case todaySince = "today_since"
    }

    struct Standing: Decodable, Sendable {
        enum TodayKind: String, Decodable, Sendable { case full, observed, receipts }

        let rank: Int
        let team: String
        let score: Double
        let passed: Int
        let attempts: Int?
        let submissions: Int
        var today: Int?
        var todayKind: TodayKind?

        enum CodingKeys: String, CodingKey {
            case rank, team, score, passed, attempts, submissions, today
            case todayKind = "today_kind"
        }

        var todayLabel: String {
            guard let today, let todayKind else { return "—" }
            switch todayKind {
            case .full: return String(today)
            case .observed: return "+\(today)"
            case .receipts: return "≥\(today)"
            }
        }
    }
}

struct RosterMember: Codable, Equatable, Sendable {
    enum Source: String, Codable, Sendable { case user, inferred, masked }
    let mask: String
    let name: String
    let source: Source
}

struct TeamStanding: Identifiable, Sendable {
    let team: String
    let standing: Leaderboard.Standing?
    let school: String
    let members: [RosterMember]
    var id: String { standing.map { "rank-\($0.rank)" } ?? "team-\(team)" }

    func names(reveal: Bool) -> String {
        members.map { member in
            guard reveal else { return member.mask }
            return member.name + (member.source == .inferred ? "†" : "")
        }.joined(separator: "、")
    }

    func matches(_ query: String, reveal: Bool) -> Bool {
        let term = query.trimmingCharacters(in: .whitespacesAndNewlines)
        return term.isEmpty || team.localizedCaseInsensitiveContains(term)
            || school.localizedCaseInsensitiveContains(term)
            || members.contains { $0.mask.contains(term) || (reveal && $0.name.contains(term)) }
    }
}

struct StandingsList: Sendable {
    static let xju = "新疆大学"

    static func submissionTotal(for rows: [TeamStanding]) -> Int? {
        let counts = rows.compactMap { $0.standing?.submissions }
        return counts.isEmpty ? nil : counts.reduce(0, +)
    }

    let ranked: [TeamStanding]
    let unranked: [TeamStanding]
    let xjuTeams: [TeamStanding]
    let linked: Int
    let hasLocalNames: Bool

    init(board: Leaderboard, roster: [RosterTeam], local: [String: [RosterMember]]) {
        // Some names contain extra spaces in the publication. Never guess through a collision.
        func key(_ name: String) -> String { name.filter { !$0.isWhitespace } }
        let byName = Dictionary(grouping: roster, by: { key($0.team) })
        let onBoard = Dictionary(grouping: board.rows, by: { key($0.team) })

        func entry(_ row: Leaderboard.Standing?, _ record: RosterTeam?) -> TeamStanding {
            guard let record else {
                return TeamStanding(team: row?.team ?? "", standing: row, school: "", members: [])
            }
            let masked = record.members.map { RosterMember(mask: $0, name: $0, source: .masked) }
            var members = masked
            // A revised team, a different order or a stale file must never transfer a name.
            if record.school == Self.xju, let extra = local[record.team],
               extra.map(\.mask) == record.members {
                members = zip(masked, extra).map { original, candidate in
                    guard candidate.source != .masked, !candidate.name.isEmpty,
                          !candidate.name.contains("*"), candidate.name.count == original.mask.count,
                          zip(original.mask, candidate.name).allSatisfy({ $0 == "*" || $0 == $1 })
                    else { return original }
                    return candidate
                }
            }
            return TeamStanding(team: row?.team ?? record.team, standing: row,
                                school: record.school, members: members)
        }
        let listed = board.rows.map { row -> TeamStanding in
            let k = key(row.team)
            let match = byName[k]
            return entry(row, match?.count == 1 && onBoard[k]?.count == 1 ? match?.first : nil)
        }
        let absent = roster.compactMap { record -> TeamStanding? in
            let k = key(record.team)
            guard byName[k]?.count == 1, onBoard[k] == nil else { return nil }
            return entry(nil, record)
        }
        ranked = listed
        unranked = absent
        linked = listed.filter { !$0.school.isEmpty }.count
        xjuTeams = (listed + absent).filter { $0.school == Self.xju }
        hasLocalNames = xjuTeams.contains { $0.members.contains { $0.source != .masked } }
    }
}
