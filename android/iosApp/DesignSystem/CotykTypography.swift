import SwiftUI

/// Eight roles matching desktop CotykTypography. System fonts handle Latin and CJK fallback;
/// requested weights are native font weights, never synthetic emboldening.
enum CotykTypography {
    static let pageTitle = Style(size: 24, lineHeight: 32, weight: .semibold)
    static let sectionTitle = Style(size: 20, lineHeight: 28, weight: .semibold)
    static let panelTitle = Style(size: 16, lineHeight: 24, weight: .semibold)
    static let body = Style(size: 14, lineHeight: 21, weight: .regular)
    static let label = Style(size: 13, lineHeight: 19, weight: .medium)
    static let metadata = Style(size: 12, lineHeight: 17, weight: .regular)
    static let numeric = Style(size: 12, lineHeight: 17, weight: .regular, monospacedDigits: true)
    static let code = Style(size: 13, lineHeight: 20, weight: .regular, design: .monospaced)

    struct Style {
        let size: CGFloat
        let lineHeight: CGFloat
        let weight: Font.Weight
        var design: Font.Design = .default
        var monospacedDigits = false

        var font: Font {
            .system(size: size, weight: weight, design: design)
        }
    }
}

struct CotykTextStyle: ViewModifier {
    let style: CotykTypography.Style
    let color: Color

    func body(content: Content) -> some View {
        content
            .font(style.font)
            .monospacedDigit(if: style.monospacedDigits)
            .lineSpacing(style.lineHeight - style.size)
            .tracking(0)
            .foregroundStyle(color)
    }
}

private extension View {
    @ViewBuilder
    func monospacedDigit(if enabled: Bool) -> some View {
        if enabled {
            self.monospacedDigit()
        } else {
            self
        }
    }
}

extension View {
    func cotykText(
        _ style: CotykTypography.Style,
        color: Color = CotykColors.textPrimary
    ) -> some View {
        modifier(CotykTextStyle(style: style, color: color))
    }
}
