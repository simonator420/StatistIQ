import SwiftUI
import FirebaseFirestore

struct MatchCard: View {
    let gameId: Int
    
    @StateObject private var vm = MatchCardViewModel()
    @ObservedObject private var teams = TeamsDirectory.shared
    @Environment(\.colorScheme) private var colorScheme
    
    private let corner: CGFloat = 14
    private let hPad: CGFloat = 16
    private let vPad: CGFloat = 10
    
    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: corner)
                //.fill(Color(.systemBackground))
                .fill(Color(colorScheme == .light ? Color.white : Color(.systemGray6)))
                .shadow(color: .black.opacity(0.08), radius: 8, x: 0, y: 2)
                .frame(height: 165)
                .padding(.horizontal, 12)
            
            if let m = vm.model {
                let home = m.winHome ?? 0
                let away = m.winAway ?? 0
                
                VStack(spacing: 8) {
                    // HEADER — time · venue
                    HStack(spacing: 6) {
                        if let start = m.startTime {
                            Text(shortTime(start))
                                .font(.custom("Jost", size: 13).weight(.medium))
                                .foregroundColor(.primary.opacity(0.68))
                        }
                        
                        Text("·")
                            .font(.custom("Jost", size: 13).weight(.medium))
                            .foregroundColor(.primary.opacity(0.68))
                        
                        if let venue = m.venue, !venue.isEmpty {
                            let city = m.venueCity ?? ""
                            let display = city.isEmpty ? venue : "\(venue), \(city)"
                            Text(display)
                                .font(.custom("Jost", size: 13).weight(.medium))
                                .foregroundColor(.primary.opacity(0.68))
                                .lineLimit(1)
                        }
                        
                        if m.seasonType == "Playoffs" {
                            Text("·")
                                .font(.custom("Jost", size: 13).weight(.medium))
                                .foregroundColor(.primary.opacity(0.68))
                            Text(cardSeriesText(m: m))
                                .font(.custom("Jost", size: 13).weight(.semibold))
                                .foregroundColor(.primary.opacity(0.72))
                                .lineLimit(1)
                        }
                    }
                    .padding(.top, vPad)
                    
                    Divider().opacity(0.12).padding(.horizontal, hPad)
                    
                    // TEAMS ROW — menší loga, zkratky
//                    HStack(alignment: .center) {
//                        teamCell(teamId: m.homeId, fallback: "HOME")
//                        
//                        VStack(spacing: 4) {
//                            Text("–")
//                                .font(.custom("Jost", size: 14))
//                                .foregroundColor(.secondary)
//                            if let edge = edgeText(home: home,
//                                                   away: away,
//                                                   homeCode: code(m.homeId),
//                                                   awayCode: code(m.awayId),
//                                                   marginFavTeamId: m.marginFavTeamId,
//                                                   marginValue: m.marginValue
//                            ) {
//                                Text(edge)
//                                    .font(.custom("Jost", size: 11))
//                                    .foregroundColor(.secondary)
//                                //                                    .padding(.horizontal, 8)
//                                //                                    .padding(.vertical, 3)
//                                    .padding(10)
//                                    .background(Color.secondary.opacity(0.10))
//                                    .clipShape(Capsule())
//                                    .lineLimit(1)
//                                    .fixedSize(horizontal: true, vertical: false)
//                            }
//                        }
//                        .layoutPriority(2)
//                        
//                        teamCell(teamId: m.awayId, fallback: "AWAY", rightAligned: true)
//                    }
                    // TEAMS COLUMN (vertical stacked team names)
                    HStack(alignment: .center) {

                        // LEFT SIDE — stacked team names
                        VStack(alignment: .leading, spacing: 8) {
                            teamRow(teamId: m.homeId, fallback: "HOME")
                            teamRow(teamId: m.awayId, fallback: "AWAY")
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)

                        if let edge = edgeText(
                            home: home,
                            away: away,
                            homeCode: code(m.homeId),
                            awayCode: code(m.awayId),
                            marginFavTeamId: m.marginFavTeamId,
                            marginValue: m.marginValue
                        ) {
                            Text(edge)
                                .font(.custom("Jost", size: 13).weight(.medium))
                                .foregroundColor(.primary.opacity(0.72))
                                .padding(.horizontal, 12)
                                .padding(.vertical, 6)
                                .background(Color.secondary.opacity(0.12))
                                .clipShape(Capsule())
                                .lineLimit(1)
                                .fixedSize(horizontal: true, vertical: false)
                        }
                    }
                    .padding(.horizontal, 25)
                    .padding(.bottom, 5)
                    
                    // PROBABILITY BAR
                    VStack(spacing: 6) {
                        ProbBar(homePct: home, awayPct: away)
                            .frame(height: 10)
                            .clipShape(Capsule())
                            .padding(.horizontal, 6)
                        
                        HStack {
                            Text("\(abbr(m.homeId)) \(m.homeWinText)")
                                .font(.custom("Jost", size: 12).weight(.medium))
                                .foregroundColor(.primary)
                                .lineLimit(1)
                                .padding(.horizontal, 6)
                            Spacer()
                            Text("\(m.awayWinText) \(abbr(m.awayId))")
                                .font(.custom("Jost", size: 12).weight(.medium))
                                .foregroundColor(.primary)
                                .lineLimit(1)
                                .padding(.horizontal, 6)
                        }
                    }
                    .padding(.horizontal, hPad)
                    .padding(.bottom, vPad)
                }
            }
        }
        .onAppear {
            teams.loadIfNeeded()
            vm.bind(gameId: gameId)
        }
        .onDisappear { vm.stop() }
    }
    
    // MARK: - Helpers
    
//    private func teamCell(teamId: Int?, fallback: String, rightAligned: Bool = false) -> some View {
//        let ab = abbr(teamId)
//        let logoImg = logo(for: teamId)
//        
//        return VStack(spacing: 10) {
//            logoImg
//                .resizable()
//                .scaledToFit()
//                .frame(width: 46, height: 46)
//                .frame(maxWidth: 110, alignment: rightAligned ? .trailing : .leading)
////                .shadow(color: .white.opacity(1), radius: 0.9, x: 0, y: 0)
//
//            Text(ab.isEmpty ? fallback : ab)
//                .font(.custom("Jost", size: 15).weight(.light))
//        
//                .foregroundColor(.primary)
//                .lineLimit(1)
//                .frame(minWidth: 80, maxWidth: .infinity, alignment: rightAligned ? .trailing : .leading)
//                .padding(.horizontal, 6)
//        }
////        .frame(maxWidth: .infinity, alignment: rightAligned ? .trailing : .leading)
//    }
    
    private func teamCell(teamId: Int?, fallback: String, rightAligned: Bool = false) -> some View {
        let team = teamId.flatMap { teams.team($0) }
        let name = team?.name ?? fallback

        // Pick color using your existing logic
        let primary = team?.primaryColor
        let secondary = team?.secondaryColor
        let opponentId = (teamId == vm.model?.homeId) ? vm.model?.awayId : vm.model?.homeId
        let opponentPrimary = opponentId.flatMap { teams.team($0)?.primaryColor }

        let color = pickTeamColor(
            primary: primary,
            secondary: secondary,
            opponentPrimary: opponentPrimary
        )

        return VStack(spacing: 8) {

            Rectangle()
                .fill(color)
                .frame(width: 46, height: 6)
                .cornerRadius(3)
                .frame(maxWidth: 110,
                       alignment: rightAligned ? .trailing : .leading)

            Text(name)
                .font(.custom("Jost-SemiBold", size: 15))
                .foregroundColor(.primary)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
                .frame(minWidth: 80,
                       maxWidth: .infinity,
                       alignment: rightAligned ? .trailing : .leading)
                .padding(.horizontal, 6)
        }
    }
    
    private func teamRow(teamId: Int?, fallback: String) -> some View {
        let team = teamId.flatMap { teams.team($0) }
        let name = team?.name ?? fallback

        // pick primary color
        let primary = team?.primaryColor
        let secondary = team?.secondaryColor
        let opponentId = (teamId == vm.model?.homeId) ? vm.model?.awayId : vm.model?.homeId
        let opponentPrimary = opponentId.flatMap { teams.team($0)?.primaryColor }
        return HStack(spacing: 8) {
            TeamLogoView(teamId: teamId, size: 30)

            Text(name)
//                .font(.custom("Jost-SemiBold", size: 16))
                .font(.custom("Jost", size: 16).weight(.semibold))
                .foregroundColor(.primary)
                .lineLimit(1)
        }
    }
    
    private func abbr(_ teamId: Int?) -> String {
        guard let id = teamId else { return "" }
        return teams.abbreviation(for: id) ?? ""
    }
    
    private func code(_ teamId: Int?) -> String {
        guard let id = teamId else { return "" }
        return teams.code(for: id) ?? ""
    }
    
    private func logo(for teamId: Int?) -> Image {
        if let id = teamId, let img = UIImage(named: "\(id)") {
            return Image(uiImage: img)
        } else {
            return Image(systemName: "shield.lefthalf.filled")
            
        }
    }
    
    private static let timeFormatter: DateFormatter = {
        let f = DateFormatter()
        f.locale = .autoupdatingCurrent
        f.timeZone = .autoupdatingCurrent
        f.timeStyle = .short
        f.dateStyle = .none
        return f
    }()

    private func shortTime(_ date: Date) -> String {
        Self.timeFormatter.string(from: date)
    }

    
    private func venueShort(_ venue: String) -> String {
        venue
            .replacingOccurrences(of: "Arena", with: "A.")
            .replacingOccurrences(of: "Center", with: "Ctr")
    }
    
    private func edgeText(home: Double, away: Double, homeCode: String, awayCode: String, marginFavTeamId: Int? = nil, marginValue: Double? = nil) -> String? {
        
        if let val = marginValue {
            let h = max(0, min(1, home))
            let a = max(0, min(1, away))
            let ab = h > a ? homeCode : awayCode
            let absVal = abs(val)
            let number = absVal.truncatingRemainder(dividingBy: 1) == 0
            ? String(Int(absVal.rounded(.up)))
            : String(format: "%.0f", absVal.rounded(.up))
            let sign = val >= 0 ? "+" : "−"
            return "\(sign)\(number) \(ab)"
        }
        
        let h = max(0, min(1, home))
        let a = max(0, min(1, away))
        let diff = abs(h - a)
        guard diff >= 0.01 else { return nil }
        let pts = Int((diff * 100).rounded())
        return h > a ? "+\(pts) \(homeCode)" : "+\(pts) \(awayCode)"
    }
    
    private func cardSeriesText(m: MatchModel) -> String {
        let hw = m.seriesHomeWins ?? 0
        let aw = m.seriesAwayWins ?? 0
        if hw == 0 && aw == 0 { return "Series 0-0" }
        if hw == aw { return "Tied \(hw)-\(aw)" }
        let homeCode = code(m.homeId)
        let awayCode = code(m.awayId)
        return hw > aw
            ? "\(homeCode) leads \(hw)-\(aw)"
            : "\(awayCode) leads \(aw)-\(hw)"
    }
    
    func ensureVisibleColor(
        picked: Color,
        primaryHex: String?,
        secondaryHex: String?,
        scheme: ColorScheme
    ) -> Color {
        let primary = Color(hex: primaryHex)
        let secondary = Color(hex: secondaryHex)

        // Simple brightness calculation
        func brightness(_ color: Color?) -> CGFloat {
            guard let color else { return 1 }
            let ui = UIColor(color)
            var r: CGFloat = 0, g: CGFloat = 0, b: CGFloat = 0, a: CGFloat = 0
            ui.getRed(&r, green: &g, blue: &b, alpha: &a)
            return (r + g + b) / 3
        }

        let p = brightness(primary)

        // THRESHOLDS:
        let tooWhite: CGFloat = 0.85   // very bright → invisible in light mode
        let tooBlack: CGFloat = 0.20   // very dark → invisible in dark mode

        // 1) If primary is too white and we're in light mode → use secondary
        if scheme == .light, p > tooWhite {
            return secondary ?? primary!
        }

        // 2) If primary is too black and we're in dark mode → use secondary
        if scheme == .dark, p < tooBlack {
            return secondary ?? primary!
        }

        // Otherwise primary is fine
        return primary!
    }
}

// MARK: - Probability bar
struct ProbBar: View {
    let homePct: Double  // 0…1
    let awayPct: Double  // 0…1
    
    var body: some View {
        GeometryReader { geo in
            let w = geo.size.width
            let home = max(0, min(1, homePct))
            let fillW = max(0, min(w, w * CGFloat(home)))
            ZStack(alignment: .leading) {
                RoundedRectangle(cornerRadius: 5)
                    .fill(Color.secondary.opacity(0.15))
                RoundedRectangle(cornerRadius: 5)
                    .fill(Color(red: 0.12, green: 0.16, blue: 0.27))
                    .frame(width: fillW)
                Rectangle()
                    .fill(Color.white.opacity(0.8))
                    .frame(width: 1)
                    .offset(x: fillW - 0.5)
                    .opacity(home > 0 && home < 1 ? 1 : 0)
            }
        }
    }
}


struct TeamHalfColorDot: View {
    let primary: Color
    let secondary: Color
    let size: CGFloat

    var body: some View {
        ZStack {
            HStack(spacing: 0) {
                primary
                secondary
            }
        }
        .frame(width: size, height: size)
        .clipShape(Circle())
        .rotationEffect(.degrees(45))
    }
}

#Preview {
    ScrollView {
        VStack(spacing: 16) {
            MatchCard(gameId: 42500115)
            MatchCard(gameId: 42500136)
        }
        .padding(.vertical)
    }
    .background(Color(.systemGroupedBackground))
}
