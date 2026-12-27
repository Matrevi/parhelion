import Foundation
import WebKit

struct RosterTeam: Codable, Equatable, Sendable {
    let school: String
    let team: String
    let members: [String]
}

@MainActor
enum HuaweiRoster {
    static let source = URL(string: "https://e.huawei.com/cn/talent/news/#/details?consultationId=5969")!

    enum Failure: LocalizedError {
        case incomplete
        case timeout

        var errorDescription: String? {
            switch self {
            case .incomplete: return "华为公示表格不完整或格式已变化"
            case .timeout: return "华为公示加载超时"
            }
        }
    }

    // Read only the rendered rows of the specified announcement, never the site's internal data.
    private static let extract = """
    (() => {
        if (location.href !== '\(source.absoluteString)') return null;
        for (const table of document.querySelectorAll('table')) {
            const cells = row => Array.from(row.cells, c => c.innerText.trim());
            if (table.rows.length <= 2 ||
                cells(table.rows[1]).join('|') !== '学校|队伍名称|队伍成员|指导老师') continue;
            return Array.from(table.rows).slice(2).map(r => cells(r).slice(0, 3));
        }
        return null;
    })()
    """

    static func fetch() async throws -> [RosterTeam] {
        try Task.checkCancellation()
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        let web = WKWebView(frame: CGRect(x: 0, y: 0, width: 1280, height: 800), configuration: config)
        defer { web.stopLoading() }
        let deadline = ContinuousClock.now + .seconds(30)
        // Keep cancellation and the deadline independent of WebKit's script callback.
        var response: Result<[[String]], Error>?
        var evaluating = false
        func requestRows() {
            evaluating = true
            web.evaluateJavaScript(extract) { result, error in
                evaluating = false
                if let rows = result as? [[String]] { response = .success(rows) }
                else if let error { response = .failure(error) }
            }
        }
        web.load(URLRequest(url: source))
        while ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(300))
            if let response { return try parse(response.get()) }
            guard web.url == source, !evaluating else { continue }
            requestRows()
        }
        throw Failure.timeout
    }

    static func parse(_ rows: [[String]]) throws -> [RosterTeam] {
        // The original publication lists 1,355 teams; reject truncated multiples of three too.
        guard rows.count >= 4065, rows.count.isMultiple(of: 3) else { throw Failure.incomplete }
        var teams: [RosterTeam] = []
        for start in stride(from: 0, to: rows.count, by: 3) {
            let group = rows[start..<(start + 3)]
            guard group.allSatisfy({ row in
                row.count == 3 && !row.contains("") && row[2].contains("*")
                    && row[0] == rows[start][0] && row[1] == rows[start][1]
            }) else { throw Failure.incomplete }
            teams.append(RosterTeam(school: rows[start][0], team: rows[start][1], members: group.map { $0[2] }))
        }
        return teams
    }
}
