import SwiftUI

/// Evaluated leaderboard rank-tier placement for a given score against problem cutoffs.
/// Displays the **next target tier** above `score` (or `#1` once `#1` is already reached).
struct RankTierPlacement: Equatable {
    /// Highest attained tier rank (1, 3, 5, 10, 30, 50), or `nil` when below the lowest cutoff.
    let reachedRank: Int?
    /// Target tier rank displayed on the capsule: the next higher tier, or `1` when already at `#1`.
    let displayRank: Int
    /// Cutoff score of `displayRank`.
    let cutoffScore: Double
    /// Next higher tier above `reachedRank` (`nil` only when already at `#1`).
    let nextRank: Int?
    let nextCutoffScore: Double?

    static func evaluate(score: Double, tiers: [RankTierCutoff]) -> RankTierPlacement? {
        let sorted = tiers
            .filter { $0.rank > 0 && $0.score.isFinite }
            .sorted { $0.rank < $1.rank }
        guard !sorted.isEmpty else { return nil }
        if let idx = sorted.firstIndex(where: { score + 0.005 >= $0.score }) {
            let hit = sorted[idx]
            let next = idx > 0 ? sorted[idx - 1] : nil
            let target = next ?? hit
            return RankTierPlacement(
                reachedRank: hit.rank,
                displayRank: target.rank,
                cutoffScore: target.score,
                nextRank: next?.rank,
                nextCutoffScore: next?.score
            )
        }
        let lowest = sorted[sorted.count - 1]
        return RankTierPlacement(
            reachedRank: nil,
            displayRank: lowest.rank,
            cutoffScore: lowest.score,
            nextRank: lowest.rank,
            nextCutoffScore: lowest.score
        )
    }

    static func tierLabel(rank: Int, lang: AppLanguage) -> String {
        rank == 1 ? lang.tr("第1", "#1") : lang.tr("前\(rank)", "Top \(rank)")
    }

    func pillText(lang: AppLanguage, isEstimated: Bool = false) -> String {
        let prefix = isEstimated ? "~" : ""
        let scoreText = String(format: "%.2f", cutoffScore)
        return "\(prefix)\(scoreText) · \(Self.tierLabel(rank: displayRank, lang: lang))"
    }
}

/// Compact clickable capsule displaying the next target leaderboard rank tier + cutoff score,
/// with a hover tooltip and click popover listing all 6 tiers (#1 / Top 3 / 5 / 10 / 30 / 50).
struct RankTierBadgeView: View {
    let problemTitle: String
    let score: Double
    let tiers: [RankTierCutoff]
    let totalTeams: Int?
    let lang: AppLanguage
    var isEstimated: Bool = false

    @UIState private var showLadder: Bool = false

    private var sortedTiers: [RankTierCutoff] {
        tiers.filter { $0.rank > 0 && $0.score.isFinite }.sorted { $0.rank < $1.rank }
    }

    private var placement: RankTierPlacement? {
        RankTierPlacement.evaluate(score: score, tiers: sortedTiers)
    }

    private func tierColor(for rank: Int) -> Color {
        switch rank {
        case 1: return Color(red: 0.78, green: 0.54, blue: 0.04)
        case 3: return Color(red: 0.56, green: 0.32, blue: 0.92)
        case 5: return Color(red: 0.16, green: 0.52, blue: 0.94)
        case 10: return Color(red: 0.07, green: 0.62, blue: 0.58)
        case 30: return Color(red: 0.14, green: 0.66, blue: 0.40)
        case 50: return Color(red: 0.36, green: 0.44, blue: 0.72)
        default: return .secondary
        }
    }

    private func palette(for placement: RankTierPlacement) -> (fg: Color, bg: Color, icon: String) {
        let c = tierColor(for: placement.displayRank)
        if placement.reachedRank == 1 && placement.nextRank == nil {
            return (c, c.opacity(0.16), "trophy.fill")
        }
        return (c, c.opacity(0.13), "flag.fill")
    }

    private func tooltipText(for p: RankTierPlacement) -> String {
        let ladder = sortedTiers.map { t in
            "\(RankTierPlacement.tierLabel(rank: t.rank, lang: lang)) \(String(format: "%.2f", t.score))"
        }.joined(separator: " · ")
        let targetLabel = RankTierPlacement.tierLabel(rank: p.displayRank, lang: lang)
        let header: String
        if let nextS = p.nextCutoffScore {
            let gap = max(0.0, nextS - score)
            header = lang.tr(
                String(format: "下一档 %@: %.2f (差 %.2f)", targetLabel, nextS, gap),
                String(format: "Next %@: %.2f (%.2f away)", targetLabel, nextS, gap)
            )
        } else {
            header = lang.tr(
                String(format: "已达%@: %.2f", targetLabel, p.cutoffScore),
                String(format: "At %@: %.2f", targetLabel, p.cutoffScore)
            )
        }
        return "\(header) | \(lang.tr("全部档位", "All tiers")): \(ladder) (\(lang.tr("点击展开", "Click for details")))"
    }

    var body: some View {
        if let p = placement {
            let style = palette(for: p)
            Button {
                showLadder.toggle()
            } label: {
                HStack(spacing: 3.5) {
                    Image(systemName: style.icon)
                        .font(.system(size: 8.5, weight: .semibold))
                    Text(p.pillText(lang: lang, isEstimated: isEstimated))
                        .font(.system(size: 10, weight: .semibold, design: .monospaced))
                        .lineLimit(1)
                }
                .foregroundStyle(style.fg)
                .padding(.horizontal, 7)
                .padding(.vertical, 2.5)
                .background(Capsule(style: .continuous).fill(style.bg))
            }
            .buttonStyle(.plain)
            .fixedSize(horizontal: true, vertical: false)
            .help(tooltipText(for: p))
            .popover(isPresented: $showLadder, arrowEdge: .bottom) {
                ladderPopover(placement: p)
            }
        }
    }

    private func ladderPopover(placement: RankTierPlacement) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Text(problemTitle)
                    .font(.system(size: 12, weight: .bold))
                Text(lang.tr("榜单档位分", "Rank Tiers"))
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(.secondary)
                Spacer()
                if let total = totalTeams, total > 0 {
                    Text(lang.tr("\(total) 队", "\(total) teams"))
                        .font(.system(size: 10.5, design: .monospaced))
                        .foregroundStyle(.secondary)
                }
            }

            Divider()

            VStack(spacing: 4) {
                ForEach(sortedTiers, id: \.rank) { tier in
                    let reached = score + 0.005 >= tier.score
                    let isTarget = placement.displayRank == tier.rank
                    let diff = score - tier.score
                    let c = tierColor(for: tier.rank)

                    HStack(spacing: 8) {
                        Text(RankTierPlacement.tierLabel(rank: tier.rank, lang: lang))
                            .font(.system(size: 11, weight: .semibold, design: .rounded))
                            .foregroundStyle((reached || isTarget) ? c : .secondary)
                            .frame(width: 44, alignment: .leading)

                        Text(String(format: "%.2f", tier.score))
                            .font(.system(size: 11.5, weight: .bold, design: .monospaced))
                            .foregroundStyle((reached || isTarget) ? .primary : .secondary)
                            .frame(width: 52, alignment: .trailing)

                        Spacer()

                        Text(String(format: "%+.2f", diff))
                            .font(.system(size: 10.5, weight: .semibold, design: .monospaced))
                            .foregroundStyle(reached ? Color(red: 0.10, green: 0.72, blue: 0.42) : .orange)

                        Image(systemName: reached ? "checkmark.circle.fill" : (isTarget ? "flag.fill" : "circle"))
                            .font(.system(size: 10))
                            .foregroundStyle(reached ? Color(red: 0.10, green: 0.72, blue: 0.42) : (isTarget ? c : Color.secondary.opacity(0.45)))
                    }
                    .padding(.horizontal, 6)
                    .padding(.vertical, 3)
                    .background(
                        RoundedRectangle(cornerRadius: 5, style: .continuous)
                            .fill(isTarget ? c.opacity(0.14) : Color.clear)
                    )
                }
            }

            Divider()

            HStack(spacing: 6) {
                Text(isEstimated
                     ? lang.tr(String(format: "预计得分 %.2f", score), String(format: "Estimated %.2f", score))
                     : lang.tr(String(format: "本次得分 %.2f", score), String(format: "Judged %.2f", score)))
                    .font(.system(size: 10.5, weight: .semibold, design: .monospaced))
                Spacer()
                if let nextR = placement.nextRank, let nextS = placement.nextCutoffScore, nextS > score {
                    Text(lang.tr(
                        String(format: "距%@ %.2f", RankTierPlacement.tierLabel(rank: nextR, lang: lang), nextS - score),
                        String(format: "%.2f to %@", nextS - score, RankTierPlacement.tierLabel(rank: nextR, lang: lang))
                    ))
                    .font(.system(size: 10.5, design: .monospaced))
                    .foregroundStyle(.orange)
                } else if placement.reachedRank == 1 {
                    Text(lang.tr("已达榜首档位", "At #1 tier"))
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundStyle(Color(red: 0.78, green: 0.54, blue: 0.04))
                }
            }
        }
        .padding(11)
        .frame(width: 248)
    }
}
