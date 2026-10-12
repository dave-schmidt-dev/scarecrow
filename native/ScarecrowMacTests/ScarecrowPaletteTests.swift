import Foundation
import XCTest
import ScarecrowShared

final class ScarecrowPaletteTests: XCTestCase {
    func testSemanticHexValuesMatchRGBValues() throws {
        for color in Self.colors {
            let expected = try XCTUnwrap(Self.rgb(from: color.hex), "Invalid hex for \(color.name)")
            XCTAssertEqual(color.rgb.r, expected.r, accuracy: 1e-12, color.name)
            XCTAssertEqual(color.rgb.g, expected.g, accuracy: 1e-12, color.name)
            XCTAssertEqual(color.rgb.b, expected.b, accuracy: 1e-12, color.name)
        }
    }

    func testNormalTextAndActionColorsMeetContrastMinimum() {
        let textColors: [(String, (r: Double, g: Double, b: Double))] = [
            ("primary", ScarecrowDesign.Colors.primaryTextRGB),
            ("secondary", ScarecrowDesign.Colors.secondaryTextRGB),
            ("muted", ScarecrowDesign.Colors.mutedTextRGB),
            ("recording", ScarecrowDesign.Colors.recordingRGB),
            ("error", ScarecrowDesign.Colors.errorRGB),
            ("warning", ScarecrowDesign.Colors.warningRGB),
            ("success", ScarecrowDesign.Colors.successRGB),
            ("info", ScarecrowDesign.Colors.infoRGB),
            ("accent", ScarecrowDesign.Colors.accentRGB),
            ("strong accent", ScarecrowDesign.Colors.accentStrongRGB),
        ]
        let backgrounds: [(String, (r: Double, g: Double, b: Double))] = [
            ("background", ScarecrowDesign.Colors.backgroundRGB),
            ("surface", ScarecrowDesign.Colors.surfaceRGB),
        ]

        for (textName, text) in textColors {
            for (backgroundName, background) in backgrounds {
                XCTAssertGreaterThanOrEqual(
                    Self.contrastRatio(text, background), 4.5,
                    "\(textName) text on \(backgroundName) must meet normal-text contrast"
                )
            }
        }

        XCTAssertGreaterThanOrEqual(
            Self.contrastRatio(ScarecrowDesign.Colors.accentRGB, ScarecrowDesign.Colors.accentInkRGB), 4.5,
            "Gold action color against its ink color must meet normal-text contrast"
        )
    }

    private struct ColorPair {
        let name: String
        let hex: String
        let rgb: (r: Double, g: Double, b: Double)
    }

    private static let colors: [ColorPair] = [
        .init(name: "background", hex: ScarecrowDesign.Colors.backgroundHex, rgb: ScarecrowDesign.Colors.backgroundRGB),
        .init(name: "surface", hex: ScarecrowDesign.Colors.surfaceHex, rgb: ScarecrowDesign.Colors.surfaceRGB),
        .init(name: "card", hex: ScarecrowDesign.Colors.cardHex, rgb: ScarecrowDesign.Colors.cardRGB),
        .init(name: "primary text", hex: ScarecrowDesign.Colors.primaryTextHex, rgb: ScarecrowDesign.Colors.primaryTextRGB),
        .init(name: "secondary text", hex: ScarecrowDesign.Colors.secondaryTextHex, rgb: ScarecrowDesign.Colors.secondaryTextRGB),
        .init(name: "muted text", hex: ScarecrowDesign.Colors.mutedTextHex, rgb: ScarecrowDesign.Colors.mutedTextRGB),
        .init(name: "border", hex: ScarecrowDesign.Colors.borderHex, rgb: ScarecrowDesign.Colors.borderRGB),
        .init(name: "accent", hex: ScarecrowDesign.Colors.accentHex, rgb: ScarecrowDesign.Colors.accentRGB),
        .init(name: "strong accent", hex: ScarecrowDesign.Colors.accentStrongHex, rgb: ScarecrowDesign.Colors.accentStrongRGB),
        .init(name: "accent ink", hex: ScarecrowDesign.Colors.accentInkHex, rgb: ScarecrowDesign.Colors.accentInkRGB),
        .init(name: "recording", hex: ScarecrowDesign.Colors.recordingHex, rgb: ScarecrowDesign.Colors.recordingRGB),
        .init(name: "success", hex: ScarecrowDesign.Colors.successHex, rgb: ScarecrowDesign.Colors.successRGB),
        .init(name: "warning", hex: ScarecrowDesign.Colors.warningHex, rgb: ScarecrowDesign.Colors.warningRGB),
        .init(name: "error", hex: ScarecrowDesign.Colors.errorHex, rgb: ScarecrowDesign.Colors.errorRGB),
        .init(name: "info", hex: ScarecrowDesign.Colors.infoHex, rgb: ScarecrowDesign.Colors.infoRGB),
        .init(name: "disabled foreground", hex: ScarecrowDesign.Colors.disabledForegroundHex, rgb: ScarecrowDesign.Colors.disabledForegroundRGB),
        .init(name: "disabled background", hex: ScarecrowDesign.Colors.disabledBackgroundHex, rgb: ScarecrowDesign.Colors.disabledBackgroundRGB),
        .init(name: "text alias", hex: ScarecrowDesign.Colors.textHex, rgb: ScarecrowDesign.Colors.textRGB),
    ]

    private static func rgb(from hex: String) -> (r: Double, g: Double, b: Double)? {
        let digits = hex.hasPrefix("#") ? String(hex.dropFirst()) : hex
        guard digits.count == 6 else { return nil }
        let values = stride(from: 0, to: 6, by: 2).compactMap { offset -> UInt8? in
            let start = digits.index(digits.startIndex, offsetBy: offset)
            let end = digits.index(start, offsetBy: 2)
            return UInt8(digits[start..<end], radix: 16)
        }
        guard values.count == 3 else { return nil }
        return (Double(values[0]) / 255, Double(values[1]) / 255, Double(values[2]) / 255)
    }

    private static func contrastRatio(
        _ first: (r: Double, g: Double, b: Double),
        _ second: (r: Double, g: Double, b: Double)
    ) -> Double {
        func luminance(_ color: (r: Double, g: Double, b: Double)) -> Double {
            func linear(_ component: Double) -> Double {
                component <= 0.04045 ? component / 12.92 : pow((component + 0.055) / 1.055, 2.4)
            }
            return 0.2126 * linear(color.r) + 0.7152 * linear(color.g) + 0.0722 * linear(color.b)
        }

        let luminances = [luminance(first), luminance(second)].sorted()
        return (luminances[1] + 0.05) / (luminances[0] + 0.05)
    }
}
