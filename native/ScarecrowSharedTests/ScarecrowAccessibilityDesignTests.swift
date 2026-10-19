import SwiftUI
import XCTest
@testable import ScarecrowShared

/// Audit round 2 section A: control outlines meet 3:1 and motion honors Reduce Motion.
final class ScarecrowAccessibilityDesignTests: XCTestCase {
    func testControlBorderMeetsNonTextContrastOnBothSurfaces() {
        let border = ScarecrowDesign.Colors.controlBorderRGB
        for (name, background) in [("background", ScarecrowDesign.Colors.backgroundRGB),
                                   ("surface", ScarecrowDesign.Colors.surfaceRGB)] {
            XCTAssertGreaterThanOrEqual(
                Self.contrastRatio(border, background), 3.0,
                "A control outline must hold 3:1 against the \(name) (WCAG 1.4.11)")
        }
    }

    func testControlBorderHexMatchesRGBAndLeavesDecorativeDividersAlone() throws {
        let hex = ScarecrowDesign.Colors.controlBorderHex
        XCTAssertEqual(hex, "#6e7177")
        let value = try XCTUnwrap(UInt32(hex.dropFirst(), radix: 16))
        let rgb = ScarecrowDesign.Colors.controlBorderRGB
        XCTAssertEqual(rgb.r, Double((value >> 16) & 0xff) / 255, accuracy: 1e-12)
        XCTAssertEqual(rgb.g, Double((value >> 8) & 0xff) / 255, accuracy: 1e-12)
        XCTAssertEqual(rgb.b, Double(value & 0xff) / 255, accuracy: 1e-12)
        XCTAssertEqual(ScarecrowDesign.Colors.borderHex, "#36393e", "Dividers keep the accepted palette")
    }

    func testReduceMotionRemovesTheAnimation() {
        XCTAssertNil(ScarecrowDesign.Motion.animation(.easeInOut(duration: 0.2), reduceMotion: true))
        XCTAssertNotNil(ScarecrowDesign.Motion.animation(.easeInOut(duration: 0.2), reduceMotion: false))
        XCTAssertNil(ScarecrowDesign.Motion.sidebar(reduceMotion: true))
        XCTAssertNil(ScarecrowDesign.Motion.sidebar(reduceMotion: true, snap: true))
        XCTAssertNotNil(ScarecrowDesign.Motion.sidebar(reduceMotion: false))
        XCTAssertNotNil(ScarecrowDesign.Motion.sidebar(reduceMotion: false, snap: true))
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
