import SwiftUI
#if os(macOS)
import AppKit
#endif

private struct ScarecrowTextScaleKey: EnvironmentKey {
    static let defaultValue: CGFloat = 1
}

public extension EnvironmentValues {
    /// The Mac shell injects its persisted text preference once. iOS ignores it.
    var scarecrowTextScale: CGFloat {
        get { self[ScarecrowTextScaleKey.self] }
        set { self[ScarecrowTextScaleKey.self] = newValue }
    }
}

/// Semantic font description shared by text and native Mac text fields.
/// Explicit Mac points scale independently of macOS Dynamic Type support.
public struct ScarecrowFont: Sendable {
    private let style: Font.TextStyle
    private var basePointSize: CGFloat?
    private var design: Font.Design = .default
    private var requestedWeight: Font.Weight?
    private var usesMonospacedDigits = false

    private init(_ style: Font.TextStyle) { self.style = style }

    public static let largeTitle = Self(.largeTitle)
    public static let title = Self(.title)
    public static let title2 = Self(.title2)
    public static let title3 = Self(.title3)
    public static let headline = Self(.headline)
    public static let subheadline = Self(.subheadline)
    public static let body = Self(.body)
    public static let callout = Self(.callout)
    public static let footnote = Self(.footnote)
    public static let caption = Self(.caption)
    public static let caption2 = Self(.caption2)

    // Exact roles/weights/designs of ScarecrowDesign.Typography.
    public static let display = largeTitle.weight(.semibold)
    public static let section = title3.weight(.semibold)
    public static let eyebrow = caption.monospaced().weight(.bold)
    public static let metric = largeTitle.monospaced().weight(.medium)
    public static let metricInline = headline.monospaced().weight(.semibold)
    public static let label = subheadline.weight(.medium)

    public static func system(
        _ style: Font.TextStyle, design: Font.Design = .default,
        weight: Font.Weight? = nil
    ) -> Self {
        var result = Self(style)
        result.design = design
        result.requestedWeight = weight
        return result
    }

    /// Existing native controls keep their original point size at Standard.
    public static func system(size: CGFloat, weight: Font.Weight = .regular) -> Self {
        var result = Self(.body)
        result.basePointSize = size
        result.requestedWeight = weight
        return result
    }

    public func weight(_ weight: Font.Weight) -> Self {
        var result = self
        result.requestedWeight = weight
        return result
    }

    public func monospaced() -> Self {
        var result = self
        result.design = .monospaced
        return result
    }

    public func monospacedDigit() -> Self {
        var result = self
        result.usesMonospacedDigits = true
        return result
    }

    public func resolve(scale: CGFloat) -> Font {
        #if os(macOS)
        var font = Font.system(
            size: pointSize(scale: scale),
            weight: requestedWeight ?? (style == .headline ? .semibold : .regular),
            design: design)
        #else
        // Keep the original semantic fonts and system accessibility behavior.
        var font = basePointSize.map { Font.system(size: $0, weight: requestedWeight ?? .regular, design: design) }
            ?? Font.system(style, design: design, weight: requestedWeight)
        #endif
        if usesMonospacedDigits { font = font.monospacedDigit() }
        return font
    }

    #if os(macOS)
    private var nativeStyle: NSFont.TextStyle {
        switch style {
        case .largeTitle: .largeTitle
        case .title: .title1
        case .title2: .title2
        case .title3: .title3
        case .headline: .headline
        case .subheadline: .subheadline
        case .callout: .callout
        case .footnote: .footnote
        case .caption: .caption1
        case .caption2: .caption2
        default: .body
        }
    }

    public func pointSize(scale: CGFloat) -> CGFloat {
        (basePointSize ?? NSFont.preferredFont(forTextStyle: nativeStyle).pointSize) * scale
    }

    /// Native wrapping notices share the same body size as SwiftUI text.
    public func nsFont(scale: CGFloat) -> NSFont {
        let weight: NSFont.Weight
        switch requestedWeight {
        case .ultraLight: weight = .ultraLight
        case .thin: weight = .thin
        case .light: weight = .light
        case .medium: weight = .medium
        case .semibold: weight = .semibold
        case .bold: weight = .bold
        case .heavy: weight = .heavy
        case .black: weight = .black
        default: weight = style == .headline ? .semibold : .regular
        }
        return NSFont.systemFont(ofSize: pointSize(scale: scale), weight: weight)
    }
    #endif
}

private struct ScarecrowFontModifier: ViewModifier {
    let font: ScarecrowFont
    @Environment(\.scarecrowTextScale) private var scale

    func body(content: Content) -> some View {
        content.font(font.resolve(scale: scale))
    }
}

public extension View {
    /// All semantic app fonts resolve through this single environment policy.
    func scarecrowFont(_ font: ScarecrowFont) -> some View {
        modifier(ScarecrowFontModifier(font: font))
    }
}
