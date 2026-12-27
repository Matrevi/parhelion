import SwiftUI

struct CompletedSubmissionCardView: View {
    @EnvironmentObject var store: ContestStore
    @EnvironmentObject var hotStore: HotTelemetryStore
    let item: SubmissionQueueItem
    let experience: BreakthroughEntry?
    let onInspectExperience: (BreakthroughEntry) -> Void

    private var lang: AppLanguage { store.lang }
    private var isLocalUploading: Bool {
        ((hotStore.pipeline ?? store.snapshot?.scheduler.pipeline)?.isLocalBusy ?? false) || store.isLaunchingSubmit
    }

    var body: some View {
        let beforeScore = item.priorScore ?? 0.0
        let problem = store.snapshot?.problems.first(where: { $0.title == item.title })
        let equivBest = item.bestScore ?? problem?.bestScore
        let equivBestRank = item.bestEstimatedRank ?? problem?.bestEstimatedRank
        let rankTiers = problem?.rankTiers ?? []
        let passed = item.rawStatus == "Pass"
        let progressing = item.badge == "JUDGING" || item.badge == "SYNCING SCORE"
        let progressLabel = item.badge == "JUDGING" ? lang.tr("判分中", "Judging") : lang.tr("同步分数中", "Syncing score")

        SurfaceCard(padding: 11) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 7) {
                    DifficultyBadge(difficulty: item.difficulty)
                    Text(item.title)
                        .font(.system(size: 13, weight: .bold))
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Text(item.shortSha.isEmpty ? String((item.submissionId ?? "").suffix(8)) : item.shortSha)
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: true, vertical: false)
                    Text("· \(Formatters.shortTimestamp(item.finishedAt ?? item.queuedAt))")
                        .font(.system(size: 10.5, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .fixedSize(horizontal: true, vertical: false)
                    Spacer(minLength: 4)
                    if passed && !progressing, let actual = item.actualScore, actual > 0, !rankTiers.isEmpty {
                        RankTierBadgeView(
                            problemTitle: item.title,
                            score: actual,
                            tiers: rankTiers,
                            totalTeams: problem?.totalTeams,
                            lang: lang
                        )
                    }
                    if let btd = item.breakthroughDelta, btd >= store.breakthroughThreshold {
                        SemanticPill(
                            text: String(format: "%@ %+.2f", lang.tr("突破", "BREAKTHROUGH"), btd),
                            icon: "flame.fill",
                            compact: true
                        )
                        .fixedSize(horizontal: true, vertical: false)
                    }
                    if progressing {
                        HStack(spacing: 5) {
                            ProgressView().controlSize(.small)
                            Text(progressLabel).font(.caption.weight(.semibold)).foregroundStyle(Color.accentColor)
                        }
                        .fixedSize(horizontal: true, vertical: false)
                        .accessibilityElement(children: .combine)
                    } else {
                        SemanticPill(text: readableHistoryBadge())
                            .fixedSize(horizontal: true, vertical: false)
                    }
                }

                HStack(spacing: 6) {
                    QueueScoreCell(title: lang.tr("提交前分数", "Before"), main: String(format: "%.2f", beforeScore), delta: nil, mainColor: .secondary)
                    QueueArrowSeparator()
                    QueueScoreCell(title: lang.tr("预计得分", "Estimated"), main: item.estimatedScore.map { String(format: "~%.2f", $0) } ?? "—", delta: nil, mainColor: .blue)
                    QueueArrowSeparator()
                    QueueScoreCell(title: item.scoreSource == "official_timings" ? lang.tr("逐例复算", "From timings") : lang.tr("本次得分", "Judged score"),
                                   main: progressing ? progressLabel : resultText,
                                   delta: item.actualScore == nil ? nil : item.deltaScore,
                                   mainColor: progressing ? .accentColor : (passed ? .primary : .red))
                    Divider()
                        .frame(height: 24)
                        .padding(.horizontal, 2)
                    QueueScoreCell(
                        title: lang.tr("同代最高分", "Equiv Best"),
                        main: (equivBest ?? 0) > 0 ? String(format: "%.2f", equivBest!) : "—",
                        delta: nil,
                        mainColor: Color(red: 0.48, green: 0.32, blue: 0.88),
                        suffixText: equivBestRank.map { "~#\($0)" },
                        suffixColor: Color(red: 0.48, green: 0.32, blue: 0.88).opacity(0.78)
                    )
                    .help(equivBestTooltip(problem: problem, equivBest: equivBest, equivBestRank: equivBestRank, actual: item.actualScore))
                }
                .padding(.vertical, 6)
                .padding(.horizontal, 10)
                .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.035)))

                HStack(spacing: 8) {
                    Text(item.cardDisplayNote)
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)

                    Spacer()

                    if let exp = experience {
                        Button {
                            onInspectExperience(exp)
                        } label: {
                            Label(lang.tr("经验档案", "Playbook"), systemImage: "book.pages.fill")
                                .font(.system(size: 11))
                        }
                        .buttonStyle(.bordered)
                        .tint(.orange)
                        .controlSize(.mini)
                    }

                    if passed && !progressing && !item.sha.isEmpty {
                        Button {
                            Task {
                                await store.jumpSubmitNow(
                                    problem: item.title,
                                    sha: item.sha,
                                    note: lang.tr("重新提交历史版本 \(item.shortSha)", "Resubmit historical \(item.shortSha)"),
                                    force: true
                                )
                            }
                        } label: {
                            Text(isLocalUploading
                                 ? lang.tr("上传中…", "Uploading…")
                                 : lang.tr("重新提交此版", "Resubmit"))
                                .font(.system(size: 11))
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.mini)
                        .disabled(isLocalUploading)
                    }
                }
            }
        }
    }

    private func equivBestTooltip(problem: ProblemItem?, equivBest: Double?, equivBestRank: Int?, actual: Double?) -> String {
        guard let best = equivBest, best > 0 else {
            return lang.tr("暂无同代最高分记录", "No contemporary best score yet")
        }
        var parts: [String] = [
            lang.tr(String(format: "同代最高分 %.2f", best), String(format: "Contemporary Equiv Best %.2f", best))
        ]
        if let rk = equivBestRank {
            if let total = problem?.totalTeams, total > 0 {
                parts.append(lang.tr("排行榜估计排名 ~#\(rk) / \(total)", "Estimated rank ~#\(rk) / \(total)"))
            } else {
                parts.append(lang.tr("排行榜估计排名 ~#\(rk)", "Estimated rank ~#\(rk)"))
            }
        }
        if let sha = problem?.bestSha, !sha.isEmpty {
            parts.append(String(sha.prefix(7)))
        }
        if let raw = problem?.rawBestScore, raw > 0 {
            parts.append(lang.tr(String(format: "原始峰值 %.2f", raw), String(format: "Raw peak %.2f", raw)))
        }
        if let sc = actual {
            let diff = sc - best
            parts.append(lang.tr(String(format: "本次相对同代最优 %+.2f", diff), String(format: "vs Equiv Best %+.2f", diff)))
        }
        return parts.joined(separator: " · ")
    }

    private var resultText: String {
        if let score = item.actualScore { return String(format: "%.2f", score) }
        if let bound = item.scoreUpperBound { return String(format: "≤%.2f", bound) }
        return item.rawStatus == "Pass" ? "—" : readableRawStatus(item.rawStatus)
    }

    private func readableHistoryBadge() -> String {
        if item.rawStatus == "Pass" {
            guard item.actualScore != nil else { return lang.tr("通过", "Pass") }
            guard let delta = item.deltaScore else { return lang.tr("已出分", "Scored") }
            if delta == 0 { return lang.tr("持平", "Unchanged") }
            return delta > 0
                ? lang.tr("PASS ↑ 提分", "PASS ↑")
                : lang.tr("PASS ↓ 波动", "PASS ↓")
        }
        if item.rawStatus == "skipped" { return lang.tr("已忽略", "SKIPPED") }
        if item.rawStatus == "sync_error" { return lang.tr("已上传 · 同步中断", "SUBMITTED · SYNC ERR") }
        return "\(lang.tr("未通过", "FAILED")) · \(readableRawStatus(item.rawStatus))"
    }

    private func readableRawStatus(_ raw: String) -> String {
        switch raw {
        case "Wrong Answer": return lang.tr("精度未过 (WA)", "Wrong Answer")
        case "Time Limit Exceeded": return lang.tr("超时 (TLE)", "Time Limit")
        case "Runtime Error": return lang.tr("运行报错 (RE)", "Runtime Error")
        case "Compile Error": return lang.tr("编译失败 (CE)", "Compile Error")
        case "rejected": return lang.tr("本地拦截", "Rejected")
        case "sync_error": return lang.tr("同步中断", "Sync Error")
        case "skipped": return lang.tr("已跳过", "Skipped")
        default: return raw
        }
    }
}
