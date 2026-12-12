import SwiftUI
import FirebaseFirestore
import Foundation

struct MatchDetailContentView: View {
    @ObservedObject var vm: MatchDetailViewModel
    @ObservedObject var teams: TeamsDirectory
    @Binding var selectedTab: String
    @Binding var showInfoSheet: Bool
    @Binding var infoText: String
    @Environment(\.colorScheme) var colorScheme
    @State private var selectedTabIndex: Int = 0

    var body: some View {
        ZStack {
            Color(.systemGroupedBackground)
                .ignoresSafeArea()
            
            TabView(selection: $selectedTabIndex) {
                // Summary Tab
                ScrollView {
                    VStack(spacing: 0) {
                        Color.clear
                            .frame(height: 20)
                        
                        summarySection
                    }
                    .frame(maxWidth: .infinity)
                }
                .tag(0)
                
                // Head-to-Head Tab
                ScrollView {
                    VStack(spacing: 0) {
                        Color.clear
                            .frame(height: 20)
                        
                        gamesSection
                    }
                    .frame(maxWidth: .infinity)
                }
                .tag(1)
            }
            .ignoresSafeArea(edges: .bottom)
            .tabViewStyle(.page(indexDisplayMode: .never))
        }
        .onChange(of: selectedTabIndex) { oldValue, newValue in
            switch newValue {
            case 0: selectedTab = "Summary"
            case 1: selectedTab = "Head-to-Head"
            default: break
            }
        }
        .onChange(of: selectedTab) { oldValue, newValue in
            let newIndex: Int
            switch newValue {
            case "Summary": newIndex = 0
            case "Head-to-Head": newIndex = 1
            default: return
            }
            
            if newIndex != selectedTabIndex {
                selectedTabIndex = newIndex
            }
        }
        .onAppear {
            // Initialize the tab index based on selectedTab
            selectedTabIndex = selectedTab == "Summary" ? 0 : 1
        }
    }
}

private extension MatchDetailContentView {
    // MARK: - SUMMARY SECTION
    var summarySection: some View {
        VStack(spacing: 12) {
            confidenceCard
            winProbabilityCard
            predictedRangeCard
            expectedMarginCard
            overtimeCard
            injuryReportCard
            predictionSummaryCard
        }
    }

    // MARK: 1. Win Probability
    var winProbabilityCard: some View {
        infoCard {
            headerWithInfo("Win Probability", text: """
                Win Probability represents the chance each team has to win the game, based on factors like recent form, player performance, injuries, and historical matchups.
                                                        
                It's calculated using AI models trained on real game data and updated for every matchup.
                
                A higher percentage means the team is more likely to win — but upsets are always possible.
                """)
            HStack(spacing: 120) {
                Text(vm.model?.homeWinText ?? "–")
                Text(vm.model?.awayWinText ?? "–")
            }
            .font(.custom("Jost", size: 22).weight(.medium))
            .foregroundColor(mainTextColor)
        }
    }

    // MARK: 2. Predicted Range
    var predictedRangeCard: some View {
        infoCard {
            headerWithInfo("Predicted Points Range", text: """
                Predicted Points Range shows the expected scoring interval for each team based on statistical models.
                                                        
                These predictions take into account factors such as offensive and defensive efficiency, pace of play, player availability, and historical matchups.
                
                The actual score may vary, but this range provides an estimate of where the final points are most likely to fall.
                """)
            HStack(spacing: 70) {
                Text(vm.model?.homeRangeText ?? "–")
                Text(vm.model?.awayRangeText ?? "–")
            }
            .font(.custom("Jost", size: 22).weight(.medium))
            .foregroundColor(mainTextColor)
        }
    }

    // MARK: 3. Expected Margin
    var expectedMarginCard: some View {
        infoCard {
            headerWithInfo("Expected Margin of Victory", text: """
                Expected Margin of Victory indicates how many points a team is predicted to win by, on average, according to the model.
                                            
                It is calculated using factors like team strength, recent performance, player matchups, and game location.
                                                        
                A positive margin favors the listed team, while a negative margin would favor their opponent. The larger the margin, the more dominant the expected performance.
                """)

            if let m = vm.model {
                let fav = expectedMarginLabel(
                    home: m.winHome ?? 0,
                    away: m.winAway ?? 0,
                    homeCode: m.homeId.flatMap { teams.team($0)?.name } ?? "",
                    awayCode: m.awayId.flatMap { teams.team($0)?.name } ?? "",
                    marginFavTeamId: m.expectedMarginTeamId,
                    marginValue: m.expectedMarginValue
                )

                HStack(spacing: 12) {
                    expectedMarginDot(for: fav.teamId)
                    Text(fav.text ?? "–")
                        .font(.custom("Jost", size: 22).weight(.medium))
                        .foregroundColor(mainTextColor)
                        .lineLimit(1)
                        .minimumScaleFactor(0.5)
                }
            }
        }
    }

    // MARK: 4. Overtime Probability
    var overtimeCard: some View {
        infoCard {
            headerWithInfo("Overtime Probability", text: """
                Overtime Probability shows the chance the game is tied after regulation.
                                                
                It's derived from our predicted score-margin distribution.
                
                A higher value means a tighter matchup; overtime is rare, so most games are in the low single digits.
                """)
            Text(vm.model?.overtimeProbabilityText(using: teams) ?? "–")
                .font(.custom("Jost", size: 22).weight(.medium))
                .foregroundColor(mainTextColor)
        }
    }
    
    var confidenceCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            headerWithInfo("Confidence", text: """
            Confidence reflects how clear the expected edge is in this matchup.

            Low confidence means the teams look evenly matched and the game could swing either way.
            Higher confidence indicates a clearer separation, where one team is more likely to control the outcome.

            This is not a measure of prediction accuracy, but of how decisive the matchup appears based on the available data.
            """)
            .padding(.horizontal, 16)

            ConfidenceMeter(confidence: modelConfidence, color: mainTextColor)
                .padding(.horizontal, 16)

//            Divider()
//                .padding(.horizontal, 16)
//                .padding(.top, 4)
        }
        .padding(.bottom, 4)
    }

    
    var predictionSummaryCard: some View {
        predictionSummaryCardView(vm.model?.predictionSummary)
    }

    @ViewBuilder
    var injuryReportCard: some View {
        let injuries = (vm.model?.homeInjuries ?? []) + (vm.model?.awayInjuries ?? [])
        if !injuries.isEmpty {
            infoCard {
                HStack {
                    Text("Injury Report")
                        .font(.custom("Jost-Medium", size: 13))
                        .foregroundColor(.gray)
                    Spacer()
                    Text("Official status")
                        .font(.custom("Jost", size: 11).weight(.medium))
                        .foregroundColor(.gray.opacity(0.8))
                }

                ForEach(injuries.prefix(6)) { injury in
                    HStack(spacing: 12) {
                        AsyncImage(url: injury.photoURL) { phase in
                            if case .success(let image) = phase {
                                image.resizable().scaledToFill()
                            } else {
                                ZStack {
                                    Color.gray.opacity(0.16)
                                    Image(systemName: "person.fill")
                                        .foregroundColor(.gray)
                                }
                            }
                        }
                        .frame(width: 48, height: 48)
                        .clipShape(Circle())

                        VStack(alignment: .leading, spacing: 2) {
                            Text(injury.name)
                                .font(.custom("Jost", size: 15).weight(.semibold))
                                .foregroundColor(mainTextColor)
                            Text(injury.reason ?? "Status reported by the NBA")
                                .font(.custom("Jost", size: 12).weight(.medium))
                                .foregroundColor(.gray)
                                .lineLimit(1)
                        }
                        Spacer()
                        Text(injury.status)
                            .font(.custom("Jost", size: 12).weight(.semibold))
                            .foregroundColor(injury.status == "Out" ? .red : .orange)
                    }
                }
            }
        }
    }


    // MARK: - GAMES SECTION
    var gamesSection: some View {
        VStack(spacing: 17.5) {
            if vm.h2h.isEmpty {
                Text("No recent head-to-head games found.")
                    .font(.custom("Jost", size: 15).weight(.medium))
                    .foregroundColor(.gray)
                    .padding(.top, 25)
            } else {
                ForEach(vm.h2h) { g in
                    pastGameRow(g)
                }
            }
        }
    }

    @ViewBuilder
    private func pastGameRow(_ g: H2HGame) -> some View {
        let homeTeam = teams.team(g.homeId)
        let awayTeam = teams.team(g.awayId)
        let homeAbbr = homeTeam?.code ?? String(g.homeId)
        let awayAbbr = awayTeam?.code ?? String(g.awayId)
        let homeScore = g.homeScore.map(String.init) ?? "-"
        let awayScore = g.awayScore.map(String.init) ?? "-"
        let date = g.startTime?.asShortDate ?? "—"
        let venue = g.venue.map { "@ \($0)" } ?? "—"
        
        let homePrimaryHex = homeTeam?.primaryColor
        let homeSecondaryHex = homeTeam?.secondaryColor
        let awayPrimaryHex = awayTeam?.primaryColor

        let awayPrimaryHexOpp = awayTeam?.primaryColor
        let awaySecondaryHex = awayTeam?.secondaryColor
        let homePrimaryHexOpp = homeTeam?.primaryColor

        let homeColor =
            pickTeamColor(
                primary: homePrimaryHex,
                secondary: homeSecondaryHex,
                opponentPrimary: awayPrimaryHex
            )

        let awayColor =
            pickTeamColor(
                primary: awayPrimaryHexOpp,
                secondary: awaySecondaryHex,
                opponentPrimary: homePrimaryHexOpp
            )

        PastGameCard(
            homePrimaryColor: homeColor,
            awayPrimaryColor: awayColor,
            homeId: g.homeId,
            awayId: g.awayId,
            homeAbbr: homeAbbr,
            awayAbbr: awayAbbr,
            homeScore: homeScore,
            awayScore: awayScore,
            date: date,
            venue: venue
        )
    }
    
    var modelConfidence: Double {
        min(max(vm.model?.confidence ?? 0.0, 0.0), 1.0)
    }

}

private extension MatchDetailContentView {
    // MARK: - Shared UI Helpers

    var mainTextColor: Color {
        colorScheme == .light
        ? Color(red: 0.12, green: 0.16, blue: 0.27)
        : .white
    }

    func infoCard<Content: View>(@ViewBuilder content: () -> Content) -> some View {
        VStack(spacing: 10) {
            content()
        }
        .padding(10)
        .frame(maxWidth: .infinity)
        .background(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .fill(Color(colorScheme == .light ? .white : .systemGray6))
                .shadow(color: .black.opacity(0.08), radius: 8, x: 0, y: 2)
        )
        .padding(.horizontal, 12)
    }

    func headerWithInfo(_ title: String, text: String) -> some View {
        HStack(spacing: 4) {
            Text(title)
                .font(.custom("Jost-Medium", size: 13))
                .foregroundColor(.gray)
                .padding(.trailing, 2)
            Button {
                infoText = text
                showInfoSheet = true
            } label: {
                Image(systemName: "info.circle")
                    .resizable()
                    .frame(width: 16, height: 16)
                    .foregroundColor(.gray)
            }
        }
    }
    
    func predictionSummaryCardView(_ text: String?) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Match Preview")
                .font(.custom("Jost-Medium", size: 13))
                .foregroundColor(.gray)

            Text(text ?? "No preview available.")
                .font(.custom("Jost", size: 15).weight(.medium))
                .foregroundColor(mainTextColor.opacity(0.82))
                .multilineTextAlignment(.leading)
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .fill(Color(colorScheme == .light ? .white : .systemGray6))
                .shadow(color: .black.opacity(0.08), radius: 8, x: 0, y: 2)
        )
        .padding(.horizontal, 16)
    }
}

private extension MatchDetailContentView {
    // MARK: - Expected Margin Helpers

    var expectedMarginText: String {
        guard
            let value = vm.model?.expectedMarginValue,
            let favId = vm.model?.expectedMarginTeamId,
            let teamName = teams.team(favId)?.name
        else { return "–" }

        let positive = abs(value)
        let formatted = positive.truncatingRemainder(dividingBy: 1) == 0
        ? String(Int(positive))
        : String(format: "%.1f", positive)

        return "+\(formatted) \(teamName)"
    }

    private func expectedMarginDot(for teamId: Int?) -> some View {
        guard
            let tid = teamId,
            let team = teams.team(tid)
        else {
            return AnyView(
                Circle()
                    .fill(Color.gray.opacity(0.4))
                    .frame(width: 14, height: 14)
            )
        }

        let opponentId = tid == vm.model?.homeId ? vm.model?.awayId : vm.model?.homeId

        let primary = Color(hex: team.primaryColor) ?? .gray
        let secondary = Color(hex: team.secondaryColor) ?? primary

        return AnyView(
            TeamHalfColorDot(
                primary: primary,
                secondary: secondary,
                size: 14
            )
        )
    }

    
    private func expectedMarginLabel(
        home: Double,
        away: Double,
        homeCode: String,
        awayCode: String,
        marginFavTeamId: Int?,
        marginValue: Double?
    ) -> (teamId: Int?, text: String?) {
        
        // 1 — If marginValue exists → use same logic as MatchCard
        if let val = marginValue, let favTeamId = marginFavTeamId {
            let isFavHome = favTeamId == vm.model?.homeId
            let ab = isFavHome ? homeCode : awayCode
            let team = favTeamId

            let absVal = abs(val)
            let number = absVal.truncatingRemainder(dividingBy: 1) == 0
                ? String(Int(absVal.rounded(.up)))
                : String(format: "%.0f", absVal.rounded(.up))

            return (team, "+\(number) \(ab)")
        }
        
        // 2 — Otherwise fallback to win-probability favorite (MatchCard behavior)
        let h = max(0, min(1, home))
        let a = max(0, min(1, away))
        guard h != a else { return (nil, nil) }
        
        let favIsHome = h > a
        let pts = Int((abs(h - a) * 100).rounded())
        return (
            favIsHome ? vm.model?.homeId : vm.model?.awayId,
            favIsHome ? "+\(pts) \(homeCode)" : "+\(pts) \(awayCode)"
        )
    }
}

// MARK: - Date Extension
private extension Date {
    var asShortDate: String {
        let f = DateFormatter()
        f.locale = .autoupdatingCurrent
        f.timeZone = .autoupdatingCurrent
        f.dateStyle = .short
        f.timeStyle = .none
        return f.string(from: self)
    }
}
