import Foundation

extension OpsRepository {
    func leaderboard(workspace: String, refresh: Bool) async throws -> Leaderboard {
        var args = ["ranking", "--workspace", workspace, "--json"]
        if refresh { args.append("--refresh") }
        return try await decodeCLI(args, timeout: 20)
    }
}

/// The only local full-name overlay belongs to this edition. No roster travels through opsb or SSE.
struct ContestRoster: Sendable {
    static let contestId = "6a9e2d04bf41025d60f21804"
    let directory: URL

    init(home: URL? = nil) {
        let env = ProcessInfo.processInfo.environment
        let state = [env["PARHELION_HOME"], env["OPSB_HOME"]].compactMap { $0 }.first { !$0.isEmpty }
        let root = home ?? state.map { URL(fileURLWithPath: ($0 as NSString).expandingTildeInPath) }
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".parhelion")
        directory = root.appendingPathComponent("rosters/\(Self.contestId)")
    }

    func read<T: Decodable>(_ file: String, as type: T.Type) throws -> T {
        let bytes = try Data(contentsOf: directory.appendingPathComponent(file))
        return try JSONDecoder().decode(type, from: bytes)
    }

    func sync() async throws -> [RosterTeam] {
        let teams = try await HuaweiRoster.fetch()
        try Task.checkCancellation()
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
        let dest = directory.appendingPathComponent("teams.json")
        try JSONEncoder().encode(teams).write(to: dest, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: dest.path)
        return teams
    }
}
