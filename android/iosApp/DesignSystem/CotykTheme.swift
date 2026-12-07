import SwiftUI

// Cotyk 1.1.3 Quiet Precision: frozen desktop Theme.kt values, in sRGB.
// Opaque surfaces only. Do not replace these with SwiftUI materials or system colors.
enum CotykColors {
    static let canvas = Color(hex: 0x0D1117)
    static let sidebar = Color(hex: 0x0F151D)
    static let surfaceDefault = Color(hex: 0x131B25)
    static let surfaceRaised = Color(hex: 0x19232F)
    static let surfaceOverlay = Color(hex: 0x202C39)
    static let surfaceHover = Color(hex: 0x1C2733)
    static let surfaceSelected = Color(hex: 0x1B2B45)

    static let textPrimary = Color(hex: 0xE8EDF5)
    static let textSecondary = Color(hex: 0xB7C1CF)
    static let textTertiary = Color(hex: 0x929EAE)
    static let textDisabled = Color(hex: 0x788493)

    static let borderSubtle = Color(hex: 0x202A36)
    static let borderDefault = Color(hex: 0x293543)
    static let borderStrong = Color(hex: 0x384657)
    static let borderFocus = Color(hex: 0x7897FF)

    static let primaryButton = Color(hex: 0x3A62CC)
    static let interactionAccent = Color(hex: 0x82A0FF)
    static let statusSuccess = Color(hex: 0x52C994)
    static let statusWarning = Color(hex: 0xE6B86A)
    static let statusDanger = Color(hex: 0xF07878)
    static let statusInfo = Color(hex: 0x78A0FF)

    static let codeBackground = surfaceRaised
    static let codeText = textPrimary
}

enum CotykRadius {
    static let xs: CGFloat = 4
    static let sm: CGFloat = 6
    static let md: CGFloat = 8
    static let lg: CGFloat = 10
    static let xl: CGFloat = 12
}

extension Color {
    fileprivate init(hex: UInt32) {
        self.init(
            .sRGB,
            red: Double((hex >> 16) & 0xFF) / 255,
            green: Double((hex >> 8) & 0xFF) / 255,
            blue: Double(hex & 0xFF) / 255,
            opacity: 1
        )
    }
}

/// Apply at the app root. Both modifiers deliberately lock the entire hierarchy to dark.
struct CotykRoot<Content: View>: View {
    @ViewBuilder let content: Content

    var body: some View {
        content
            .tint(CotykColors.interactionAccent)
            .preferredColorScheme(.dark)
            .environment(\.colorScheme, .dark)
            .background(CotykColors.canvas.ignoresSafeArea())
    }
}

extension View {
    func cotykSurface(
        _ color: Color = CotykColors.surfaceDefault,
        radius: CGFloat = CotykRadius.lg,
        bordered: Bool = false
    ) -> some View {
        background(color)
            .clipShape(RoundedRectangle(cornerRadius: radius, style: .continuous))
            .overlay {
                if bordered {
                    RoundedRectangle(cornerRadius: radius, style: .continuous)
                        .stroke(CotykColors.borderDefault, lineWidth: 1)
                }
            }
    }

    /// The only two shadow modifiers in the design system belong to transient overlays.
    func cotykPopoverShadow() -> some View {
        background(CotykColors.surfaceOverlay, in: RoundedRectangle(cornerRadius: CotykRadius.lg))
            .shadow(color: .black.opacity(0.32), radius: 12, y: 6)
    }

    func cotykDialogShadow() -> some View {
        background(CotykColors.surfaceOverlay, in: RoundedRectangle(cornerRadius: CotykRadius.xl))
            .shadow(color: .black.opacity(0.42), radius: 24, y: 12)
    }
}
