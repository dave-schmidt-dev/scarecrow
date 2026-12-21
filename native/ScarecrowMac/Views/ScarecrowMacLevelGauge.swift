import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    /// The icon is the mute target; the meter body is the gain menu. Keeping both
    /// actions on the existing meter row leaves the capture strip compact while
    /// making the active gain visible at a glance.
    func levelGauge(
        _ label: String,
        symbol: String,
        mutedSymbol: String,
        identifier: String,
        muted: Bool,
        gain: String,
        source: String
    ) -> some View {
        ScarecrowMacLevelGauge(
            label: label,
            symbol: symbol,
            mutedSymbol: mutedSymbol,
            identifier: identifier,
            muted: muted,
            gain: gain,
            source: source,
            telemetry: model.telemetry,
            model: model
        )
    }

    private struct ScarecrowMacLevelGauge: View {
        let label: String
        let symbol: String
        let mutedSymbol: String
        let identifier: String
        let muted: Bool
        let gain: String
        let source: String
        @ObservedObject var telemetry: ScarecrowMacCaptureTelemetry
        @ObservedObject var model: ScarecrowLocalRecorderViewModel
        @Environment(\.scarecrowTextScale) private var textScale

        var body: some View {
            let value = source == "mic" ? telemetry.micLevel : telemetry.systemLevel
            let scale = ScarecrowMacLevelMeterBehavior.gaugeScale(textScale: textScale)
            let width = ScarecrowMacLevelMeterBehavior.gaugeWidth * scale
            return HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button {
                    model.setMuted(source: source, muted: !muted)
                } label: {
                    Image(systemName: muted ? mutedSymbol : symbol)
                        .scarecrowFont(.system(.body, design: .default, weight: .semibold))
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .frame(
                            minWidth: ScarecrowDesign.Metrics.minimumHitTarget,
                            minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .disabled(!model.canSendMute)
                .help(muted ? "Unmute \(label)" : "Mute \(label)")
                .accessibilityLabel(muted ? "Unmute \(label)" : "Mute \(label)")
                .accessibilityIdentifier("\(identifier)-toggle")

                ZStack(alignment: .leading) {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                        HStack(spacing: ScarecrowDesign.Spacing.xs) {
                            Text("\(label) · \(gain.capitalized)")
                            Image(systemName: "chevron.down")
                                .scarecrowFont(.caption2)
                        }
                        .scarecrowFont(.system(.body, design: .default, weight: .semibold))
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        ScarecrowMacLevelMeter(level: muted ? 0 : value, isMuted: muted)
                            .frame(width: width, alignment: .leading)
                            // Bare shapes surface as an unknown role that
                            // VoiceOver skips; an indicator reads its band.
                            .accessibilityRepresentation {
                                ProgressView(value: ScarecrowMacLevelMeterBehavior.scaledLevel(
                                    value, muted: muted))
                                    .accessibilityLabel("\(label) level")
                                    .accessibilityValue(ScarecrowMacLevelMeterBehavior.accessibilityValue(
                                        value, muted: muted))
                                    .accessibilityAddTraits(.updatesFrequently)
                            }
                            .accessibilityIdentifier("\(identifier)-level")
                    }
                    .frame(width: width, alignment: .leading)
                    .frame(
                        minHeight: ScarecrowDesign.Metrics.minimumHitTarget,
                        alignment: .leading)
                    .allowsHitTesting(false)

                    // A native borderless Menu only renders part of a composite
                    // label on macOS. Keep the visible ladder in SwiftUI and let
                    // the transparent menu target cover the whole gain row.
                    Menu {
                        ForEach(["low", "normal", "high"], id: \.self) { preset in
                            Button(preset.capitalized) { model.setGain(source: source, preset: preset) }
                        }
                    } label: {
                        Color.clear
                            .frame(width: width, height: ScarecrowDesign.Metrics.minimumHitTarget)
                            .contentShape(Rectangle())
                    }
                    .disabled(!model.canSetGain)
                    // Borderless shrinks the click target to its own chevron,
                    // which lands on the label's first letter. The plain button
                    // style keeps the whole clear label clickable.
                    .menuStyle(.button)
                    .buttonStyle(.plain)
                    .menuIndicator(.hidden)
                    .accessibilityLabel("\(label) gain")
                    .accessibilityValue("\(gain.capitalized), \(muted ? "muted" : "active")")
                    .accessibilityIdentifier(identifier)
                }
            }
            .opacity(muted ? 0.55 : 1)
            .frame(
                minWidth: width,
                maxWidth: ScarecrowMacLevelMeterBehavior.gaugeMaxWidth * scale,
                alignment: .leading)
            .disabled(!model.supportsAudioControls || !model.canStop)
        }
    }

    /// A segmented ladder rather than a continuous bar. A single filled capsule
    /// vanished at idle -- an empty track reads as a divider -- while discrete
    /// segments stay legible unlit, make the clip zone a fixed position rather
    /// than a color change, and need no animation loop to look alive.
    private struct ScarecrowMacLevelMeter: View {
        let level: Double
        var isMuted = false

        private static let segmentCount = 12
        private static let segmentSpacing: CGFloat = 2
        private static let segmentHeight: CGFloat = 8

        var body: some View {
            let lit = ScarecrowMacLevelMeterBehavior.litSegments(level, muted: isMuted)
            let peakIndex = ScarecrowMacLevelMeterBehavior.peakIndex(level, muted: isMuted) ?? -1
            return HStack(spacing: Self.segmentSpacing) {
                ForEach(0..<Self.segmentCount, id: \.self) { index in
                    RoundedRectangle(cornerRadius: 1.5, style: .continuous)
                        .fill(Self.segmentColor(
                            index: index, lit: lit, peakIndex: peakIndex, muted: isMuted))
                        // The meter is a fixed-width Menu label. Without a
                        // flexible width proposal, each shape collapses to its
                        // intrinsic width and the ladder disappears.
                        .frame(maxWidth: .infinity)
                }
            }
            .frame(height: Self.segmentHeight)
        }

        private static func segmentColor(
            index: Int, lit: Int, peakIndex: Int, muted: Bool
        ) -> Color {
            if muted { return Color.scarecrowTextMuted.opacity(0.16) }
            let fraction = Double(index + 1) / Double(segmentCount)
            let full: Color
            if fraction > ScarecrowMacLevelMeterBehavior.clipFraction {
                full = Color.scarecrowError
            } else if fraction > ScarecrowMacLevelMeterBehavior.cautionFraction {
                full = Color.scarecrowAccent
            } else {
                full = Color.scarecrowSuccess
            }
            if index < lit { return full }
            if index == peakIndex { return full.opacity(0.7) }
            return Color.scarecrowTextMuted.opacity(0.22)
        }
    }
}
