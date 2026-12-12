import SwiftUI
import FirebaseFirestore
import FirebaseAuth

// ── Config ────────────────────────────────────────────────────────────────────
// Change `id` to a new string to show the popup again to all users.
// Set `playoffTeamIds` to the 16 playoff team IDs from Firebase.

struct AnnouncementConfig {
    let id: String
    let title: String
    let subtitle: String
    let voteLabel: String
    let showUntil: Date
    let playoffTeamIds: [Int]

    var seenKey: String { "announcement_seen_\(id)" }
    var wasSeen: Bool { UserDefaults.standard.bool(forKey: seenKey) }
    var isExpiredByDate: Bool { Date() > showUntil }
    func markSeen() { UserDefaults.standard.set(true, forKey: seenKey) }

    static let current = AnnouncementConfig(
        id: "nba_playoffs_2026",
        title: "Playoffs Are Here!",
        subtitle: "Who do you got winning the championship?",
        voteLabel: "Tap a team to cast your vote",
        showUntil: {
            var c = Calendar(identifier: .gregorian)
            c.timeZone = TimeZone(identifier: "UTC")!
            return c.date(from: DateComponents(year: 2026, month: 5, day: 12))!
        }(),
        playoffTeamIds: [
            // Eastern Conference
            140, // Detroit Pistons
            153, // Orlando Magic
            133, // Boston Celtics
            154, // Philadelphia 76ers
            151, // New York Knicks
            132, // Atlanta Hawks
            137, // Cleveland Cavaliers
            159, // Toronto Raptors
            // Western Conference
            152, // Oklahoma City Thunder
            155, // Phoenix Suns
            158, // San Antonio Spurs
            156, // Portland Trail Blazers
            139, // Denver Nuggets
            149, // Minnesota Timberwolves
            145, // Los Angeles Lakers
            142, // Houston Rockets
        ]
    )
}

// ── Popup View ────────────────────────────────────────────────────────────────

struct AnnouncementPopup: View {
    let config: AnnouncementConfig
    var onDismiss: () -> Void

    @ObservedObject private var teams = TeamsDirectory.shared
    @State private var voted = false

    // Stable fallback ID for users with no account and no identifierForVendor
    private let anonymousDeviceId: String = {
        let key = "anonymous_device_id"
        if let stored = UserDefaults.standard.string(forKey: key) { return stored }
        let new = UUID().uuidString
        UserDefaults.standard.set(new, forKey: key)
        return new
    }()

    private var teamsToShow: [FirebaseTeam] {
        let nba = teams.teams.values.filter { $0.nba_team }
        if config.playoffTeamIds.isEmpty {
            return nba.sorted { $0.name < $1.name }
        }
        return config.playoffTeamIds.compactMap { teams.team($0) }
    }

    var body: some View {
        ZStack {
            Color.black.opacity(0.55)
                .ignoresSafeArea()

            VStack(spacing: 0) {
                // Header
                VStack(spacing: 6) {
                    Text("🏆")
                        .font(.system(size: 44))
                        .padding(.top, 24)
                    Text(config.title)
                        .font(.custom("Jost", size: 22).weight(.bold))
                        .foregroundColor(.white)
                    Text(config.subtitle)
                        .font(.custom("Jost-Regular", size: 15))
                        .foregroundColor(.white.opacity(0.75))
                        .multilineTextAlignment(.center)
                        .padding(.horizontal, 24)
                }
                .padding(.bottom, 12)

                if voted {
                    VStack(spacing: 10) {
                        Image(systemName: "checkmark.circle.fill")
                            .font(.system(size: 52))
                            .foregroundColor(.green)
                        Text("Vote submitted!")
                            .font(.custom("Jost", size: 18).weight(.semibold))
                            .foregroundColor(.white)
                    }
                    .padding(.vertical, 32)
                } else {
                    Text(config.voteLabel)
                        .font(.custom("Jost-Regular", size: 13))
                        .foregroundColor(.white.opacity(0.55))
                        .padding(.bottom, 8)

                    LazyVGrid(
                        columns: Array(repeating: GridItem(.flexible(), spacing: 10), count: 4),
                        spacing: 10
                    ) {
                        ForEach(teamsToShow) { team in
                            teamCell(team)
                        }
                    }
                    .padding(.horizontal, 14)
                    .padding(.bottom, 8)
                }

                Divider().background(Color.white.opacity(0.15))

                Button {
                    config.markSeen()
                    onDismiss()
                } label: {
                    Text(voted ? "Close" : "Maybe Later")
                        .font(.custom("Jost-Regular", size: 15))
                        .foregroundColor(.white.opacity(0.6))
                        .padding(.vertical, 14)
                }
            }
            .background(
                RoundedRectangle(cornerRadius: 22)
                    .fill(Color(red: 0.12, green: 0.16, blue: 0.27))
            )
            .overlay(
                RoundedRectangle(cornerRadius: 22)
                    .stroke(Color.white.opacity(0.08), lineWidth: 1)
            )
            .padding(.horizontal, 22)
        }
    }

    @ViewBuilder
    private func teamCell(_ team: FirebaseTeam) -> some View {
        let bg = Color(hex: team.primaryColor) ?? Color.white.opacity(0.12)
        let fg = Color(hex: team.secondaryColor) ?? Color.white
        Button { submitVote(teamId: team.id) } label: {
            VStack(spacing: 3) {
                TeamLogoView(teamId: team.id, size: 34)
                Text(team.code)
                    .font(.custom("Jost", size: 13).weight(.bold))
                    .foregroundColor(fg)
                Text(team.abbreviation)
                    .font(.custom("Jost-Regular", size: 10))
                    .foregroundColor(fg.opacity(0.75))
                    .lineLimit(1)
                    .minimumScaleFactor(0.7)
            }
            .frame(maxWidth: .infinity)
            .padding(.vertical, 10)
            .background(
                RoundedRectangle(cornerRadius: 10)
                    .fill(bg)
            )
        }
    }

    private func submitVote(teamId: Int) {
        let db = Firestore.firestore()
        let userId = Auth.auth().currentUser?.uid
            ?? UIDevice.current.identifierForVendor?.uuidString
            ?? anonymousDeviceId

        db.collection("polls")
            .document(config.id)
            .collection("votes")
            .document(userId)
            .setData(["teamId": teamId, "timestamp": FieldValue.serverTimestamp()])

        config.markSeen()
        withAnimation(.easeInOut(duration: 0.25)) { voted = true }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.8) { onDismiss() }
    }
}
