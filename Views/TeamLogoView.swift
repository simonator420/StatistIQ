import SwiftUI

/// Displays the official NBA team mark served by ESPN's team-logo CDN.
/// Team IDs are StatistIQ's stable Firebase IDs from `team_ids.csv`.
struct TeamLogoView: View {
    let teamId: Int?
    var size: CGFloat = 40

    private static let espnSlugByTeamId: [Int: String] = [
        132: "atl", 133: "bos", 134: "bkn", 135: "cha", 136: "chi",
        137: "cle", 138: "dal", 139: "den", 140: "det", 141: "gsw",
        142: "hou", 143: "ind", 144: "lac", 145: "lal", 146: "mem",
        147: "mia", 148: "mil", 149: "min", 150: "no", 151: "ny",
        152: "okc", 153: "orl", 154: "phi", 155: "phx", 156: "por",
        157: "sac", 158: "sa", 159: "tor", 160: "utah", 161: "wsh"
    ]

    private var logoURL: URL? {
        guard let teamId, let slug = Self.espnSlugByTeamId[teamId] else { return nil }
        return URL(string: "https://a.espncdn.com/i/teamlogos/nba/500/\(slug).png")
    }

    var body: some View {
        AsyncImage(url: logoURL, transaction: Transaction(animation: .easeInOut(duration: 0.2))) { phase in
            switch phase {
            case .success(let image):
                image
                    .resizable()
                    .scaledToFit()
            case .empty:
                ProgressView()
                    .controlSize(.small)
            case .failure:
                fallback
            @unknown default:
                fallback
            }
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }

    private var fallback: some View {
        Image(systemName: "shield.lefthalf.filled")
            .resizable()
            .scaledToFit()
            .foregroundStyle(.secondary)
            .padding(size * 0.18)
    }
}
