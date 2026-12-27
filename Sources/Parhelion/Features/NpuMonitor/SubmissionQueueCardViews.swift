import SwiftUI

struct CandidateSubmissionCardView: View {
    @EnvironmentObject var store: ContestStore
    @EnvironmentObject var hotStore: HotTelemetryStore
    let item: SubmissionQueueItem
    let rankIndex: Int
    @ObservedObject var clock: WallClockTicker
    @UIState private var confirmRiskySubmit: Bool = false

    private var lang: AppLanguage { store.lang }
    private var pipeline: LivePipelineState? { hotStore.pipeline ?? store.snapshot?.scheduler.pipeline }
    private var isWaitingCooldown: Bool { pipeline?.phase == "waiting_cooldown" }
    private var isLocalUploading: Bool { ((pipeline?.isLocalBusy ?? false) && !isWaitingCooldown) || store.isLaunchingSubmit }
    private var needsForceConfirm: Bool {
        let b = item.badge.uppercased()
        return b.contains("CIRCUIT") || b.contains("REJECTED")
    }

    var body: some View {
        let isCrit = item.badge == "CRITICAL RESTORE"
        let problem = store.snapshot?.problems.first(where: { $0.title == item.title })
        let equivBest = item.bestScore ?? problem?.bestScore
        let equivBestRank = item.bestEstimatedRank ?? problem?.bestEstimatedRank
        let rankTiers = problem?.rankTiers ?? []
        let tierRefScore = item.estimatedScore ?? (item.currentScore > 0 ? item.currentScore : nil)
        let expDelta = (item.estimatedScore ?? item.currentScore) - item.currentScore
        let noiseFloor = hotStore.schedulerHot?.noiseFloorDelta ?? store.snapshot?.scheduler.noiseFloorDelta ?? 1.9
        let exploreOn = (item.gates.exploreEligible ?? false) || item.badge.uppercased().contains("EXPLORE")
        let ucbLabel: String? = {
            guard let ucb = item.gates.ucbDelta, item.estimatedScore != nil else { return nil }
            guard (ucb - expDelta) >= 0.8, (exploreOn || ucb >= noiseFloor) else { return nil }
            return String(format: "%@ %+.1f", lang.tr("乐观", "UCB"), ucb)
        }()
        let cdRem = clock.cooldownRemaining(endsAt: pipeline?.cooldownEndsEpoch ?? hotStore.schedulerHot?.cooldownEndsEpoch ?? store.snapshot?.scheduler.cooldownEndsEpoch)

        SurfaceCard(highlighted: rankIndex == 1 || isCrit, highlightColor: isCrit ? .red : .accentColor, padding: 11) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 7) {
                    Text("#\(rankIndex)")
                        .font(.system(size: 11, weight: .heavy, design: .monospaced))
                        .foregroundStyle(rankIndex == 1 ? .white : .secondary)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(Capsule().fill(rankIndex == 1 ? Color.accentColor : Color.primary.opacity(0.08)))

                    DifficultyBadge(difficulty: item.difficulty)
                    Text(item.title)
                        .font(.system(size: 13, weight: .bold))
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Text(item.shortSha)
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: true, vertical: false)
                    Text("· \(Formatters.shortTimestamp(item.queuedAt))")
                        .font(.system(size: 10.5, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .fixedSize(horizontal: true, vertical: false)
                    Spacer(minLength: 4)
                    if let refScore = tierRefScore, refScore > 0, !rankTiers.isEmpty {
                        RankTierBadgeView(
                            problemTitle: item.title,
                            score: refScore,
                            tiers: rankTiers,
                            totalTeams: problem?.totalTeams,
                            lang: lang,
                            isEstimated: item.estimatedScore != nil
                        )
                    }
                    if let btd = item.breakthroughDelta, btd >= store.breakthroughThreshold {
                        SemanticPill(
                            text: String(format: "%@ %+.2f", lang.tr("预计突破", "BREAKTHROUGH"), btd),
                            icon: "flame.fill",
                            compact: true
                        )
                        .fixedSize(horizontal: true, vertical: false)
                    }
                    if let rank = item.archiveRank {
                        SemanticPill(text: lang.tr("候选第\(rank)名", "TOP \(rank)/3"), compact: true)
                            .fixedSize(horizontal: true, vertical: false)
                    }
                    SemanticPill(text: readableCandidateBadge(item, cdRem: cdRem))
                        .fixedSize(horizontal: true, vertical: false)
                }

                HStack(spacing: 6) {
                    QueueScoreCell(
                        title: lang.tr("提交前分数", "Before"),
                        main: String(format: "%.2f", item.currentScore),
                        delta: nil,
                        mainColor: item.currentScore == 0 ? .red : .primary
                    )
                    QueueArrowSeparator()
                    QueueScoreCell(
                        title: lang.tr("预计得分", "Estimated"),
                        main: item.estimatedScore.map { String(format: "~%.2f", $0) } ?? "—",
                        delta: item.estimatedScore != nil ? expDelta : nil,
                        mainColor: .blue,
                        ucbLabel: ucbLabel,
                        ucbHighlighted: exploreOn
                    )
                    QueueArrowSeparator()
                    QueueScoreCell(
                        title: lang.tr("评测结果", "Judged"),
                        main: lang.tr("待提交", "Pending"),
                        delta: nil,
                        mainColor: .secondary
                    )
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
                    .help(equivBestTooltip(problem: problem, equivBest: equivBest, equivBestRank: equivBestRank))
                }
                .padding(.vertical, 6)
                .padding(.horizontal, 10)
                .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.035)))

                if !item.displayNote.isEmpty {
                    Text(item.cardDisplayNote)
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                }

                HStack(spacing: 8) {
                    Text(gateSummaryText(item, cdRem: cdRem))
                        .font(.system(size: 10.5, weight: .medium))
                        .foregroundStyle(gateSummaryColor(item, cdRem: cdRem))

                    Spacer()

                    if item.canSkip {
                        Button(lang.tr("忽略", "Skip")) {
                            Task { await store.skipCandidate(problem: item.title, sha: item.sha) }
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                    }

                    Button {
                        if needsForceConfirm {
                            confirmRiskySubmit = true
                        } else {
                            Task { await store.jumpSubmitNow(problem: item.title, sha: item.sha, note: item.note, force: true) }
                        }
                    } label: {
                        if isLocalUploading {
                            Label(lang.tr("打包上传中，请稍候", "Uploading, please wait"), systemImage: "hourglass")
                                .font(.system(size: 11.5, weight: .semibold))
                        } else if isWaitingCooldown {
                            Label(
                                cdRem > 0
                                    ? lang.tr("替换预约 (\(cdRem)s)", "Replace (\(cdRem)s)")
                                    : lang.tr("替换并提交", "Replace & Submit"),
                                systemImage: "arrow.triangle.2.circlepath"
                            )
                            .font(.system(size: 11.5, weight: .semibold))
                        } else if rankIndex == 1 {
                            Label(
                                cdRem > 0
                                    ? lang.tr("预约提交 (冷却 \(cdRem)s)", "Schedule (\(cdRem)s)")
                                    : lang.tr("立即提交", "Submit Now"),
                                systemImage: "paperplane.fill"
                            )
                            .font(.system(size: 11.5, weight: .semibold))
                        } else {
                            Label(
                                cdRem > 0
                                    ? lang.tr("插队预约 (\(cdRem)s)", "Jump (\(cdRem)s)")
                                    : lang.tr("插队提交", "Jump Queue"),
                                systemImage: "bolt.fill"
                            )
                            .font(.system(size: 11.5, weight: .semibold))
                        }
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(isCrit ? .red : .accentColor)
                    .controlSize(.small)
                    .disabled(isLocalUploading || item.badge.uppercased().contains("ESCAPE") || !item.gates.safetyOk)
                }
            }
        }
        .alert(lang.tr("确认强制覆盖门禁提交？", "Force Submit Blocked Candidate?"), isPresented: $confirmRiskySubmit) {
            Button(lang.tr("取消", "Cancel"), role: .cancel) {}
            Button(lang.tr("确认强制提交", "Force Submit"), role: .destructive) {
                Task { await store.jumpSubmitNow(problem: item.title, sha: item.sha, note: item.note, force: true) }
            }
        } message: {
            Text("\(item.title) (\(item.shortSha)) · \(item.badge)")
        }
    }

    private func equivBestTooltip(problem: ProblemItem?, equivBest: Double?, equivBestRank: Int?) -> String {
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
        return parts.joined(separator: " · ")
    }

    private func readableCandidateBadge(_ item: SubmissionQueueItem, cdRem: Int) -> String {
        let u = item.badge.uppercased()
        if u.contains("ESCAPE") { return lang.tr("逃逸硬锁 · 禁止提交", "ESCAPE LOCK") }
        if u.contains("TEST FAILED") { return lang.tr("本地用例未通过 · HELD", "LOCAL TEST FAILED") }
        if u.contains("NOT TESTED") { return lang.tr("缺少测试记录 · HELD", "NOT TESTED") }
        if !item.gates.safetyOk { return lang.tr("缺少精度记录 · HELD", "SAFETY HELD") }
        if u.contains("REJECTED") { return lang.tr("门禁拒绝 · REJECTED", "REJECTED") }
        if u.contains("CRITICAL") { return lang.tr("榜上0分 · 建议恢复", "CRITICAL RESTORE") }
        if u.contains("NOT EVALUATED") || item.gates.evaluated == false { return lang.tr("未评估", "NOT EVALUATED") }
        if u.contains("WAITING") { return lang.tr("等待提交槽位", "WAITING FOR SLOT") }
        if u.contains("CIRCUIT") || !item.gates.circuitOk { return lang.tr("连6发无突破", "CIRCUIT OPEN") }
        if u.contains("HOLD") || u.contains("LOW") || !item.gates.noiseOk { return lang.tr("提分较小 · 可插队", "HOLD · LOW GAIN") }
        if !item.gates.allPass { return lang.tr("门禁未通过 · HELD", "GATE HELD") }
        // Live cooldown overrides stale cold "RATE WAIT" so badge never contradicts Submit button.
        if cdRem > 0 && u.contains("RATE") { return lang.tr("冷却等待 (\(cdRem)s) · RATE", "RATE WAIT (\(cdRem)s)") }
        if u.contains("EXPLORE") { return lang.tr("探索通道 · EXPLORE", "EXPLORE") }
        return lang.tr("待提交 · READY", "READY")
    }

    private func gateSummaryColor(_ item: SubmissionQueueItem, cdRem: Int) -> Color {
        let u = item.badge.uppercased()
        if u.contains("ESCAPE") || u.contains("REJECTED") || !item.gates.safetyOk { return .red }
        if u.contains("CRITICAL") { return Color(red: 0.12, green: 0.70, blue: 0.42) }
        if !item.gates.allPass || u.contains("WAITING") || (cdRem > 0 && u.contains("RATE")) { return .orange }
        return Color(red: 0.12, green: 0.70, blue: 0.42)
    }

    private func gateSummaryText(_ item: SubmissionQueueItem, cdRem: Int) -> String {
        let u = item.badge.uppercased()
        if u.contains("ESCAPE") {
            if let step = item.nextStep, !step.isEmpty {
                return lang.tr("🔒 逃逸硬锁 · 下一步：\(step)", "🔒 ESCAPE LOCK · next: \(step)")
            }
            return lang.tr(
                "🔒 逃逸硬锁激活：需先复现线上 WA/TLE 并通过 verify-escape 解锁",
                "🔒 ESCAPE LOCK: add reproducer & pass verify-escape before submitting"
            )
        }
        if u.contains("NOT EVALUATED") || item.gates.evaluated == false {
            return lang.tr("… 提交门禁尚未评估", "… Not evaluated by the submission gate yet")
        }
        if u.contains("TEST FAILED") {
            return lang.tr("⚠ 本地用例未通过：修复失败用例后重测", "⚠ Local cases failed: fix them and re-test")
        }
        if !item.gates.safetyOk { return lang.tr("⚠ 缺少完整服务端精度测试记录", "⚠ Missing NPU extended validation") }
        if u.contains("CRITICAL") { return lang.tr("✓ 历史高分验证通过，可立即恢复", "✓ Validated best SHA ready to restore") }
        if u.contains("REJECTED") {
            return lang.tr("⛔ 门禁拒绝提交", "⛔ Rejected by submission gate")
        }
        if !item.gates.circuitOk {
            return lang.tr("⚠ 12h 连续未突破（熔断开启 · 请切换基线或插队覆盖）", "⚠ Circuit breaker open (switch baseline or override)")
        }
        if !item.gates.noiseOk {
            return lang.tr("✓ 精度通过 · 预计涨幅低于自动阈值 (可手动插队)", "✓ Precision OK · Below noise floor (Jump Queue allowed)")
        }
        if !item.gates.allPass {
            return lang.tr("⚠ 未通过全部提交门禁", "⚠ Not all gate stages passed")
        }
        if u.contains("WAITING") {
            return lang.tr("⏳ 门禁通过 · 等待空闲的提交槽位", "⏳ Gates passed · Waiting for a free submission slot")
        }
        if cdRem > 0 && u.contains("RATE") {
            return lang.tr("⏳ 门禁通过 · 等待冷却剩余 \(cdRem)s", "⏳ Gates passed · Cooldown \(cdRem)s left")
        }
        return lang.tr("✓ 本地精度与防抖门禁全部通过", "✓ All gate stages passed")
    }
}
