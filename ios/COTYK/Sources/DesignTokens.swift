import SwiftUI

/// COTYK 设计令牌（UI-FIX-2 质感增强）：三层表面体系 + 文字三级对比度 + 收敛品牌渐变。
/// 深色为主基调：页面底极弱深靛渐变（135°），侧栏玻璃回归（白 10% 磨砂 + 白 16% 描边），
/// 卡片白 10% + 白 18% 描边 + 柔和 elevation；浅色模式提供可用回退组；只管视觉，不动布局。
enum DesignTokens {
    // MARK: - 品牌渐变轴（青 → 蓝 → 紫）：仅保留给 主按钮 / 列表左条选中指示 / 调度区卡片描边 / 侧栏 Logo 徽标

    static let axisCyan = Color(red: 0x22 / 255, green: 0xD3 / 255, blue: 0xEE / 255)
    static let axisBlue = Color(red: 0x3B / 255, green: 0x82 / 255, blue: 0xF6 / 255)
    static let axisPurple = Color(red: 0x8B / 255, green: 0x5C / 255, blue: 0xF6 / 255)

    /// 品牌渐变轴主方向（左上 → 右下）
    static var brandAxis: LinearGradient {
        LinearGradient(colors: [axisCyan, axisBlue, axisPurple],
                       startPoint: .topLeading, endPoint: .bottomTrailing)
    }

    /// 水平渐变轴（左边条 / 描边用）
    static var brandAxisHorizontal: LinearGradient {
        LinearGradient(colors: [axisCyan, axisBlue, axisPurple],
                       startPoint: .leading, endPoint: .trailing)
    }

    /// 纯色品牌点缀：渐变禁用处（选中胶囊 / 控件 tint）的替代
    static let brandAccent: Color = axisBlue

    // MARK: - 三层表面体系

    /// 页面底（第一层）：极弱深靛渐变 135°（#0A1734 → #0E2046），观感仍近纯色但有呼吸感，禁死平单色
    static let pageBaseTop = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor(red: 0x0A / 255, green: 0x17 / 255, blue: 0x34 / 255, alpha: 1)
            : UIColor(red: 0xF4 / 255, green: 0xF5 / 255, blue: 0xFB / 255, alpha: 1)
    })

    static let pageBaseBottom = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor(red: 0x0E / 255, green: 0x20 / 255, blue: 0x46 / 255, alpha: 1)
            : UIColor(red: 0xE9 / 255, green: 0xEB / 255, blue: 0xF6 / 255, alpha: 1)
    })

    /// 页面底色：深靛渐变 135°（topLeading → bottomTrailing），浅色为同族浅渐变回退
    static var pageBackground: AnyShapeStyle {
        AnyShapeStyle(
            LinearGradient(colors: [pageBaseTop, pageBaseBottom],
                           startPoint: .topLeading, endPoint: .bottomTrailing)
        )
    }

    /// 侧栏（第二层）玻璃基底：深色 #071022，上覆白 10% 磨砂（sidebarFrostTint）成玻璃
    static let sidebarBackground = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor(red: 0x07 / 255, green: 0x10 / 255, blue: 0x22 / 255, alpha: 1)
            : UIColor(red: 0xEA / 255, green: 0xEC / 255, blue: 0xF6 / 255, alpha: 1)
    })

    /// 侧栏白 10% 磨砂层：叠在 sidebarBackground 上形成玻璃质感，与内容区保持可辨明度差
    static let sidebarFrostTint = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor.white.withAlphaComponent(0.10)
            : UIColor.white.withAlphaComponent(0.55)
    })

    /// 侧栏右缘 1px 描边：深色白 16%（玻璃描边，比弱化分隔线更亮一档）
    static let sidebarEdgeStroke = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor.white.withAlphaComponent(0.16)
            : UIColor.black.withAlphaComponent(0.12)
    })

    /// 1px 分隔线：深色白 12%，浅色黑 12%
    static let hairlineDivider = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor.white.withAlphaComponent(0.12)
            : UIColor.black.withAlphaComponent(0.12)
    })

    // MARK: - 文字三级（对页面底对比：主 ≈16:1 / 次 ≈10:1 / 弱化 ≈5:1，均 ≥5:1）

    /// 主文字 #F2F5FA（约 95% 白）
    static let textPrimary = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor(red: 0xF2 / 255, green: 0xF5 / 255, blue: 0xFA / 255, alpha: 1)
            : UIColor(red: 0x17 / 255, green: 0x1F / 255, blue: 0x33 / 255, alpha: 1)
    })

    /// 次级文字 #B9C2D6
    static let textSecondary = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor(red: 0xB9 / 255, green: 0xC2 / 255, blue: 0xD6 / 255, alpha: 1)
            : UIColor(red: 0x4F / 255, green: 0x5B / 255, blue: 0x74 / 255, alpha: 1)
    })

    /// 弱化/占位文字 #7E889E（不许更暗）：时间戳、占位、说明性小字
    static let textTertiary = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor(red: 0x7E / 255, green: 0x88 / 255, blue: 0x9E / 255, alpha: 1)
            : UIColor(red: 0x7E / 255, green: 0x88 / 255, blue: 0x9E / 255, alpha: 1)
    })

    /// 列表选中高亮底：白 10%（列表选中统一语言，配合左条/品牌点缀）
    static let selectionHighlight = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor.white.withAlphaComponent(0.10)
            : UIColor.black.withAlphaComponent(0.06)
    })

    // MARK: - 玻璃卡片组（白 10% 填充 + 白 18% 描边 + 柔和 elevation；玻璃只作卡片，禁用作文字底色）

    /// 玻璃填充：深色白 10%，浅色白 65%（浅底上保证卡片明度差）
    static let glassFill = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor.white.withAlphaComponent(0.10)
            : UIColor.white.withAlphaComponent(0.65)
    })

    /// 1px 描边：深色白 18%，浅色白 80%
    static let glassStroke = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor.white.withAlphaComponent(0.18)
            : UIColor.white.withAlphaComponent(0.80)
    })

    /// 输入框底：深色白 6%，浅色白 70%（聚焦时品牌 2px 描边，见 ChatView 输入栏）
    static let inputFieldFill = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor.white.withAlphaComponent(0.06)
            : UIColor.white.withAlphaComponent(0.70)
    })

    /// hover 态高亮层：深色白 6%（iPad 指针悬停交互层，非玻璃面）
    static let hoverTint = Color(UIColor { trait in
        trait.userInterfaceStyle == .dark
            ? UIColor.white.withAlphaComponent(0.06)
            : UIColor.black.withAlphaComponent(0.05)
    })

    /// 第三层表面：卡片底（账本卡/收件箱卡等浮出列表的内容容器）
    static let cardBackground = glassFill
    /// 胶囊/芯片底：Tab 胶囊、次要按钮等非激活态填充
    static let chipBackground = glassFill

    /// 磨砂材质（系统自适应深浅）
    static let glassMaterial: Material = .ultraThinMaterial

    // MARK: - 圆角体系：卡片 16 / 大卡片·弹层 20 / 按钮 12 / chip 全圆

    static let glassCornerRadius: CGFloat = 16
    static let glassCornerRadiusLarge: CGFloat = 20
    static let buttonCornerRadius: CGFloat = 12
}

// MARK: - 玻璃卡片与按钮样式

extension View {
    /// 玻璃卡片：白 10% 填充 + 1px 白 18% 描边 + 品牌圆角 + 柔和 elevation（黑 25%、模糊 20、y 偏移 6）
    func cotykGlassCard(cornerRadius: CGFloat = DesignTokens.glassCornerRadius,
                        fill: Color = DesignTokens.glassFill,
                        stroke: Color = DesignTokens.glassStroke) -> some View {
        background(
            RoundedRectangle(cornerRadius: cornerRadius)
                .fill(fill)
        )
        .overlay(
            RoundedRectangle(cornerRadius: cornerRadius)
                .strokeBorder(stroke, lineWidth: 1)
        )
        .clipShape(RoundedRectangle(cornerRadius: cornerRadius))
        .shadow(color: .black.opacity(0.25), radius: 20, y: 6)
    }

    /// 品牌渐变描边高亮（调度区/选中容器）：玻璃底 + 渐变 1.5px 描边
    func cotykGradientStroke(cornerRadius: CGFloat = DesignTokens.glassCornerRadius,
                             lineWidth: CGFloat = 1.5) -> some View {
        background(
            RoundedRectangle(cornerRadius: cornerRadius)
                .fill(DesignTokens.glassFill)
        )
        .overlay(
            RoundedRectangle(cornerRadius: cornerRadius)
                .strokeBorder(DesignTokens.brandAxisHorizontal, lineWidth: lineWidth)
        )
        .clipShape(RoundedRectangle(cornerRadius: cornerRadius))
    }
}

/// 主按钮：品牌渐变轴底 + 白字 + 圆角 12 + 柔和品牌投影
struct COTYKPrimaryButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.subheadline.weight(.semibold))
            .foregroundColor(.white)
            .padding(.horizontal, 14)
            .padding(.vertical, 8)
            .background(DesignTokens.brandAxis)
            .clipShape(RoundedRectangle(cornerRadius: DesignTokens.buttonCornerRadius))
            .shadow(color: DesignTokens.axisBlue.opacity(0.35), radius: 8, y: 4)
            .opacity(configuration.isPressed ? 0.8 : 1)
    }
}

/// 次按钮：玻璃底 + 描边 + 圆角 12；iPad 指针悬停叠加白 6% 高亮
struct COTYKGlassButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        GlassButtonBody(configuration: configuration)
    }

    private struct GlassButtonBody: View {
        let configuration: Configuration
        @State private var hovered = false

        var body: some View {
            configuration.label
                .font(.subheadline.weight(.medium))
                .foregroundColor(DesignTokens.textPrimary)
                .padding(.horizontal, 14)
                .padding(.vertical, 8)
                .background {
                    ZStack {
                        RoundedRectangle(cornerRadius: DesignTokens.buttonCornerRadius)
                            .fill(DesignTokens.glassFill)
                        if hovered {
                            RoundedRectangle(cornerRadius: DesignTokens.buttonCornerRadius)
                                .fill(DesignTokens.hoverTint)
                        }
                    }
                }
                .overlay(
                    RoundedRectangle(cornerRadius: DesignTokens.buttonCornerRadius)
                        .strokeBorder(DesignTokens.glassStroke, lineWidth: 1)
                )
                .onHover { hovered = $0 }
                .opacity(configuration.isPressed ? 0.8 : 1)
        }
    }
}
