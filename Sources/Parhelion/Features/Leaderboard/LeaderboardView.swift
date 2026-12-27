import SwiftUI

struct LeaderboardView: View {
    let contest: ContestSummary
    let lang: AppLanguage
    let automatic: Bool

    enum Scope { case ranked, xju, unranked }
    @State private var scope: Scope = .ranked
    @State private var query = ""
    @State private var reveal = true
    @State private var board: Leaderboard?
    @State private var list: StandingsList?
    @State private var refreshing = false
    @State private var refreshID = 0
    @State private var resync = false
    @State private var boardError = false
    @State private var rosterError = false
    @State private var nameError = false
    @State private var now = Date()

    private var isICT: Bool { board?.contestId == ContestRoster.contestId }
    private var todayStart: String? {
        guard let start = Formatters.parseISO(board?.todaySince) else { return nil }
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = Formatters.shanghaiTimeZone
        guard calendar.isDate(start, inSameDayAs: now) else { return nil }
        return String(Formatters.shortTimestamp(board?.todaySince).suffix(5))
    }

    private var officialURL: URL? {
        guard let url = URL(string: contest.contestUrl), ["http", "https"].contains(url.scheme),
              url.host != nil else { return nil }
        return url.lastPathComponent == "ranking" ? url : url.appendingPathComponent("ranking")
    }

    var body: some View {
        VStack(spacing: 0) {
            header
            Divider()
            if let list {
                controls(list)
                Divider()
                standings(list)
            } else if boardError {
                ContentUnavailableView {
                    Label(lang.tr("无法加载排行榜", "Leaderboard unavailable"), systemImage: "wifi.exclamationmark")
                } description: {
                    Text(lang.tr("请检查网络和当前工作区的赛事配置。", "Check the network and workspace contest settings."))
                } actions: {
                    Button(lang.tr("重试", "Retry")) { requestRefresh() }
                }
            } else {
                ProgressView(lang.tr("正在读取官方榜单…", "Loading standings…"))
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .task(id: refreshID) { await load() }
        .onReceive(Timer.publish(every: 60, on: .main, in: .common).autoconnect()) { date in
            now = date
            if automatic && !refreshing { requestRefresh() }
        }
    }

    private func requestRefresh(roster: Bool = false) {
        resync = roster
        refreshID += 1
    }

    private func load() async {
        refreshing = true
        defer { if !Task.isCancelled { refreshing = false } }
        let storage = ContestRoster()
        do {
            let result: Leaderboard
            if resync, let board { result = board }
            else {
                result = try await OpsRepository().leaderboard(workspace: contest.workspace, refresh: refreshID > 0)
                try Task.checkCancellation()
                boardError = false
            }
            let usesRoster = result.contestId == ContestRoster.contestId
            var records: [RosterTeam] = []
            var local: [String: [RosterMember]] = [:]
            if usesRoster {
                records = (try? storage.read("teams.json", as: [RosterTeam].self)) ?? []
                do {
                    local = try storage.read("members.json", as: [String: [RosterMember]].self)
                    nameError = false
                } catch {
                    nameError = FileManager.default.fileExists(atPath: storage.directory.appendingPathComponent("members.json").path)
                }
            }
            now = Date()
            board = result
            list = StandingsList(board: result, roster: records, local: local)
            guard usesRoster, resync || records.isEmpty else { return }
            do {
                let updated = try await storage.sync()
                try Task.checkCancellation()
                list = StandingsList(board: result, roster: updated, local: local)
                rosterError = false
            } catch {
                if !Task.isCancelled { rosterError = true }
            }
        } catch {
            if !Task.isCancelled { boardError = true }
        }
    }

    private var header: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 8) {
                    Text(lang.tr("赛事排行榜", "Leaderboard")).font(.title2.bold())
                    if let list {
                        Text(lang.tr("\(list.ranked.count) 队上榜", "\(list.ranked.count) ranked"))
                            .font(.callout).foregroundStyle(.secondary)
                    }
                    if refreshing { ProgressView().controlSize(.small) }
                }
                Text(contest.title).lineLimit(1).truncationMode(.middle)
                    .font(.callout).foregroundStyle(.secondary)
            }
            Spacer()
            if let todayStart {
                VStack(alignment: .trailing, spacing: 3) {
                    Text(lang.tr("今日提交（北京）", "Today · UTC+8")).foregroundStyle(.secondary)
                    Text(lang.tr("+ 自 \(todayStart) 起　≥ 本机回执", "+ since \(todayStart)   ≥ receipts"))
                        .monospacedDigit()
                }
                .font(.caption)
                .help(lang.tr("无前缀为全天计数，+ 为首份榜单后的增量，≥ 为本队按提交回执核实的最低发数。",
                              "Plain counts cover the day. + shows the change since the first snapshot. ≥ is a lower bound from team receipts."))
                Divider().frame(height: 28)
            }
            if let board {
                VStack(alignment: .trailing, spacing: 3) {
                    if board.stale || boardError {
                        Label(lang.tr("刷新失败 · 上次结果", "Offline · Last result"), systemImage: "exclamationmark.triangle")
                            .foregroundStyle(.orange)
                    } else {
                        Text(lang.tr("更新时间（北京）", "Updated · UTC+8")).foregroundStyle(.secondary)
                    }
                    Text(Formatters.shortTimestamp(board.fetchedAt)).monospacedDigit()
                }.font(.caption)
            }
            if let officialURL {
                Link(destination: officialURL) {
                    Label(lang.tr("官方榜单", "Official"), systemImage: "arrow.up.right.square")
                }
            }
            Button { requestRefresh() } label: {
                Label(lang.tr("刷新榜单", "Refresh"), systemImage: "arrow.clockwise")
            }.disabled(refreshing)
        }
        .padding(.horizontal, 20).padding(.vertical, 16)
    }

    private func controls(_ list: StandingsList) -> some View {
        HStack(spacing: 16) {
            if isICT {
                Picker("", selection: $scope) {
                    Text(lang.tr("总榜", "Ranked")).tag(Scope.ranked)
                    Text(lang.tr("新疆大学", "XJU") + " \(list.xjuTeams.count)").tag(Scope.xju)
                    Text(lang.tr("未上榜", "Unranked") + " \(list.unranked.count)").tag(Scope.unranked)
                }
                .labelsHidden().pickerStyle(.segmented).fixedSize()
            }
            if !contest.teamName.isEmpty, let mine = list.ranked.first(where: { $0.team == contest.teamName })?.standing {
                Button {
                    scope = .ranked
                    query = contest.teamName
                } label: {
                    Label(lang.tr("本队 #\(mine.rank) · \(mine.submissions) 发",
                                  "My team #\(mine.rank) · \(mine.submissions) submissions"), systemImage: "scope")
                        .monospacedDigit().lineLimit(1)
                }
                .help(contest.teamName)
            }
            Spacer(minLength: 2)
            if list.hasLocalNames {
                Button { reveal.toggle() } label: {
                    Image(systemName: reveal ? "eye" : "eye.slash")
                }.help(lang.tr("切换本机姓名与公示脱敏姓名", "Toggle local and masked names"))
            }
            HStack(spacing: 8) {
                Image(systemName: "magnifyingglass").foregroundStyle(.secondary)
                TextField(lang.tr("搜队伍、学校或队员", "Team, school or member"), text: $query)
                    .textFieldStyle(.plain)
                if !query.isEmpty {
                    Button { query = "" } label: { Image(systemName: "xmark.circle.fill") }
                        .buttonStyle(.plain).foregroundStyle(.secondary)
                }
            }
            .padding(.horizontal, 10).frame(minWidth: 175, maxWidth: 280, minHeight: 30)
            .background(.quaternary.opacity(0.45), in: RoundedRectangle(cornerRadius: 8))
        }
        .controlSize(.regular)
        .padding(.horizontal, 20).padding(.vertical, 14)
    }

    private func standings(_ list: StandingsList) -> some View {
        let source = scope == .ranked ? list.ranked : scope == .xju ? list.xjuTeams : list.unranked
        let visible = query.isEmpty ? source : source.filter { $0.matches(query, reveal: reveal) }
        return VStack(spacing: 0) {
            StandingsTable(rows: visible, mine: contest.teamName, lang: lang, reveal: reveal, todayStart: todayStart)
                .overlay {
                    if visible.isEmpty {
                        ContentUnavailableView(lang.tr("没有匹配的队伍", "No matching teams"),
                                               systemImage: "magnifyingglass")
                    }
                }
            Divider()
            HStack(spacing: 16) {
                Text(lang.tr("显示 \(visible.count) 队", "\(visible.count) shown")).monospacedDigit()
                if let total = StandingsList.submissionTotal(for: visible) {
                    Text(lang.tr("合计提交 \(total.formatted()) 发", "\(total.formatted()) submissions"))
                        .monospacedDigit().foregroundStyle(.primary)
                        .help(lang.tr("仅统计筛选结果中已上榜队伍的累计提交发数", "Includes ranked teams in the current results only"))
                }
                if isICT {
                    if rosterError {
                        Label(lang.tr("公示同步失败", "Roster sync failed"), systemImage: "exclamationmark.triangle")
                            .foregroundStyle(.orange)
                    } else {
                        Text(lang.tr("已关联 \(list.linked) 队", "\(list.linked) matched"))
                    }
                    if nameError {
                        Text(lang.tr("本机姓名读取失败", "Local names unavailable")).foregroundStyle(.orange)
                    } else if list.hasLocalNames && reveal {
                        Text(lang.tr("† 本机推定，未核实　* 公示脱敏", "† Inferred, unverified   * Masked"))
                    }
                    Spacer()
                    Link(lang.tr("晋级公示", "Roster"), destination: HuaweiRoster.source)
                    Button(lang.tr("同步公示", "Sync roster")) { requestRefresh(roster: true) }
                        .controlSize(.small).disabled(refreshing)
                } else {
                    Spacer()
                }
            }
            .font(.caption).foregroundStyle(.secondary)
            .padding(.horizontal, 20).frame(minHeight: 44)
        }
    }
}

private struct StandingsTable: View {
    let rows: [TeamStanding]
    let mine: String
    let lang: AppLanguage
    let reveal: Bool
    let todayStart: String?

    var body: some View {
        Table(rows) {
            TableColumn(lang.tr("排名", "Rank")) { row in
                let rank = row.standing?.rank
                Text(rank.map(String.init) ?? "—")
                    .font(.system(.body, design: .rounded, weight: .semibold))
                    .foregroundStyle((rank ?? 4) <= 3 ? Color.orange : Color.secondary)
                    .monospacedDigit()
            }
            .width(min: 38, ideal: 38, max: 54)
            .alignment(.center)
            TableColumn(lang.tr("队伍", "Team")) { row in
                let own = row.team == mine && !mine.isEmpty
                HStack(spacing: 6) {
                    if own { Image(systemName: "scope").foregroundStyle(Color.accentColor) }
                    Text(verbatim: row.team).fontWeight(own ? .bold : .medium)
                        .foregroundStyle(own ? Color.accentColor : Color.primary)
                }.lineLimit(1).help(row.team)
            }.width(min: 100)
            TableColumn(lang.tr("学校", "School")) { row in
                Text(row.school.isEmpty ? "—" : row.school)
                    .foregroundStyle(row.school == StandingsList.xju ? Color.accentColor : Color.secondary)
                    .lineLimit(1).help(row.school)
            }.width(min: 88, ideal: 88)
            TableColumn(lang.tr("总分", "Score")) { row in
                Text(row.standing.map { String(format: "%.2f", $0.score) } ?? "—")
                    .monospacedDigit().fontWeight(.semibold)
            }
            .width(min: 62, ideal: 62, max: 88)
            .alignment(.trailing)
            TableColumn(lang.tr("提交发数", "Submissions")) { row in
                Text(row.standing.map { lang.tr("\($0.submissions) 发", String($0.submissions)) } ?? "—")
                    .monospacedDigit().fontWeight(.medium)
            }
            .width(min: lang == .zh ? 62 : 86, ideal: lang == .zh ? 62 : 86, max: 98)
            .alignment(.center)
            TableColumn(lang.tr("今日提交", "Today")) { row in
                dailyCount(row.standing)
            }
            .width(min: 60, ideal: 60, max: 90)
            .alignment(.center)
            TableColumn(lang.tr("队伍成员", "Members")) { row in
                let names = row.names(reveal: reveal)
                Text(names.isEmpty ? "—" : names).lineLimit(1).help(names)
            }.width(min: 154)
            TableColumn(lang.tr("通过题数", "Passed")) { row in
                numeric(row.standing?.passed)
            }
            .width(min: 55, ideal: 55, max: 78)
            .alignment(.center)
            TableColumn(lang.tr("尝试题数", "Tried")) { row in
                numeric(row.standing?.attempts)
            }
            .width(min: 55, ideal: 55, max: 78)
            .alignment(.center)
        }
        .tableStyle(.inset(alternatesRowBackgrounds: true))
        .environment(\.defaultMinListRowHeight, 40)
    }

    private func numeric(_ value: Int?) -> some View {
        Text(value.map(String.init) ?? "—").monospacedDigit().foregroundStyle(.secondary)
    }

    @ViewBuilder
    private func dailyCount(_ standing: Leaderboard.Standing?) -> some View {
        if let todayStart, let standing, let kind = standing.todayKind, let count = standing.today {
            Text(standing.todayLabel)
                .monospacedDigit()
                .foregroundStyle(count > 0 ? Color.primary : Color.secondary)
                .help(dailyExplanation(kind, start: todayStart))
        } else {
            Text("—").foregroundStyle(.secondary)
        }
    }

    private func dailyExplanation(_ kind: Leaderboard.Standing.TodayKind, start: String) -> String {
        switch kind {
        case .full: return lang.tr("从北京时间零点起的提交发数", "Submissions since midnight, UTC+8")
        case .observed: return lang.tr("北京时间 \(start) 起新增的提交发数，之前的记录未知",
                                      "Increase since \(start) UTC+8. Earlier submissions are unknown.")
        case .receipts: return lang.tr("北京时间零点起本队已核实的提交回执数，实际发数可能更多",
                                      "Unique team receipts since midnight UTC+8. Actual submissions may be higher.")
        }
    }
}
