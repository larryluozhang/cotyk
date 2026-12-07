import SwiftUI

/// Compact row with a physical-looking one-unit rule, hover, and a 3-unit selected accent.
/// There is intentionally no card spacing, gradient, shadow, or pill-shaped status background.
struct CotykRow<Content: View>: View {
    let isSelected: Bool
    let action: () -> Void
    @ViewBuilder let content: Content
    @State private var isHovered = false

    var body: some View {
        Button(action: action) {
            content
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 16)
                .padding(.vertical, 8)
                .background(isSelected ? CotykColors.surfaceSelected : (isHovered ? CotykColors.surfaceHover : .clear))
                .overlay(alignment: .leading) {
                    if isSelected {
                        CotykColors.interactionAccent.frame(width: 3)
                    }
                }
                .overlay(alignment: .bottom) {
                    CotykColors.borderSubtle.frame(height: 1)
                }
        }
        .buttonStyle(.plain)
        .onHover { isHovered = $0 }
    }
}

/// A status must always carry text. The dot is decorative and hidden from accessibility.
struct CotykStatus: View {
    let text: String
    let color: Color

    var body: some View {
        HStack(spacing: 5) {
            Circle()
                .fill(color)
                .frame(width: 6, height: 6)
                .accessibilityHidden(true)
            Text(text)
        }
        .cotykText(.metadata, color: CotykColors.textSecondary)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(Text(text))
    }
}

struct CotykPrimaryButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var isEnabled

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .cotykText(.label, color: isEnabled ? .white : CotykColors.textDisabled)
            .padding(.horizontal, 16)
            .padding(.vertical, 8)
            .background(
                isEnabled ? (configuration.isPressed ? CotykColors.interactionAccent : CotykColors.primaryButton) : CotykColors.surfaceHover,
                in: RoundedRectangle(cornerRadius: CotykRadius.md, style: .continuous)
            )
    }
}

struct CotykQuietButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var isEnabled

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .cotykText(
                .label,
                color: isEnabled ? (configuration.isPressed ? CotykColors.textPrimary : CotykColors.textSecondary) : CotykColors.textDisabled
            )
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
            .background(
                configuration.isPressed ? CotykColors.surfaceHover : .clear,
                in: RoundedRectangle(cornerRadius: CotykRadius.sm, style: .continuous)
            )
    }
}

extension ButtonStyle where Self == CotykPrimaryButtonStyle {
    static var cotykPrimary: CotykPrimaryButtonStyle { CotykPrimaryButtonStyle() }
}

extension ButtonStyle where Self == CotykQuietButtonStyle {
    static var cotykQuiet: CotykQuietButtonStyle { CotykQuietButtonStyle() }
}

struct CotykDivider: View {
    var body: some View {
        CotykColors.borderSubtle.frame(height: 1)
    }
}
