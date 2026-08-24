import Foundation
#if canImport(SwiftUI)
import SwiftUI
#endif

/// Scarecrow design tokens and palette shared across iOS and macOS platforms.
public enum ScarecrowDesign: Sendable {
    public enum Colors: Sendable {
        public static let backgroundHex = "#151716"
        public static let cardHex = "#20231F"
        public static let accentHex = "#D8B66A"
        public static let successHex = "#6F8B62"
        public static let textHex = "#E8ECE5"
        public static let errorHex = "#C96B4B"

        public static let backgroundRGB = (r: 21.0 / 255.0, g: 23.0 / 255.0, b: 22.0 / 255.0)
        public static let cardRGB = (r: 32.0 / 255.0, g: 35.0 / 255.0, b: 31.0 / 255.0)
        public static let accentRGB = (r: 216.0 / 255.0, g: 182.0 / 255.0, b: 106.0 / 255.0)
        public static let successRGB = (r: 111.0 / 255.0, g: 139.0 / 255.0, b: 98.0 / 255.0)
        public static let textRGB = (r: 232.0 / 255.0, g: 236.0 / 255.0, b: 229.0 / 255.0)
        public static let errorRGB = (r: 201.0 / 255.0, g: 107.0 / 255.0, b: 75.0 / 255.0)
    }

    public enum Metrics: Sendable {
        public static let cardCornerRadius: Double = 18.0
        public static let buttonCornerRadius: Double = 12.0
        public static let standardPadding: Double = 16.0
        public static let ringLineWidth: Double = 16.0
    }
}

#if canImport(SwiftUI)
public extension Color {
    static let scarecrowSharedBackground = Color(
        red: ScarecrowDesign.Colors.backgroundRGB.r,
        green: ScarecrowDesign.Colors.backgroundRGB.g,
        blue: ScarecrowDesign.Colors.backgroundRGB.b
    )
    static let scarecrowSharedCard = Color(
        red: ScarecrowDesign.Colors.cardRGB.r,
        green: ScarecrowDesign.Colors.cardRGB.g,
        blue: ScarecrowDesign.Colors.cardRGB.b
    )
    static let scarecrowSharedAccent = Color(
        red: ScarecrowDesign.Colors.accentRGB.r,
        green: ScarecrowDesign.Colors.accentRGB.g,
        blue: ScarecrowDesign.Colors.accentRGB.b
    )
    static let scarecrowSharedSuccess = Color(
        red: ScarecrowDesign.Colors.successRGB.r,
        green: ScarecrowDesign.Colors.successRGB.g,
        blue: ScarecrowDesign.Colors.successRGB.b
    )
    static let scarecrowSharedText = Color(
        red: ScarecrowDesign.Colors.textRGB.r,
        green: ScarecrowDesign.Colors.textRGB.g,
        blue: ScarecrowDesign.Colors.textRGB.b
    )
    static let scarecrowSharedError = Color(
        red: ScarecrowDesign.Colors.errorRGB.r,
        green: ScarecrowDesign.Colors.errorRGB.g,
        blue: ScarecrowDesign.Colors.errorRGB.b
    )
}
#endif
