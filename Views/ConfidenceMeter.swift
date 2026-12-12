import SwiftUI

struct ConfidenceMeter: View {
    var confidence: Double // 0.0 ... 1.0
    var color: Color = .blue

    private var clamped: Double {
        min(max(confidence, 0.0), 1.0)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {

            // Title – matches other card headers
//            Text("Confidence")
//                .font(.custom("Jost-Medium", size: 13))
//                .foregroundColor(.gray)

            ZStack(alignment: .leading) {

                // Gradient bar (smooth, modern)
                LinearGradient(
                    gradient: Gradient(colors: [
                        Color(red: 0.93, green: 0.26, blue: 0.39),
                        Color(red: 0.95, green: 0.49, blue: 0.36),
                        Color(red: 0.98, green: 0.73, blue: 0.31),
                        Color(red: 0.60, green: 0.80, blue: 0.40),
                        Color(red: 0.20, green: 0.65, blue: 0.53)
                    ]),
                    startPoint: .leading,
                    endPoint: .trailing
                )
                .frame(height: 14)
                .clipShape(Capsule())

                // Indicator
                GeometryReader { geo in
                    let x = clamped * geo.size.width

                    Capsule()
                        .fill(color)
                        .frame(width: 6, height: 20)
                        .shadow(color: .black.opacity(0.25), radius: 2, x: 0, y: 1)
                        .offset(x: x - 3, y: 0)
                }
            }
            .frame(height: 20)

            // LOW / HIGH labels (quiet, supportive)
            HStack {
                Text("Low")
                Spacer()
                Text("High")
            }
            .font(.custom("Jost", size: 11).weight(.medium))
            .foregroundColor(.primary.opacity(0.65))
        }
    }
}


struct Triangle: Shape {
    func path(in rect: CGRect) -> Path {
        var path = Path()
        path.move(to: CGPoint(x: rect.midX, y: rect.minY))
        path.addLine(to: CGPoint(x: rect.maxX, y: rect.maxY))
        path.addLine(to: CGPoint(x: rect.minX, y: rect.maxY))
        path.closeSubpath()
        return path
    }
}


// Preview
struct ConfidenceMeter_Previews: PreviewProvider {
    static var previews: some View {
        VStack(spacing: 40) {
            ConfidenceMeter(confidence: 0.35)
            ConfidenceMeter(confidence: 0.65)
            ConfidenceMeter(confidence: 0.15)
        }
        .padding()
        .previewLayout(.sizeThatFits)
    }
}
