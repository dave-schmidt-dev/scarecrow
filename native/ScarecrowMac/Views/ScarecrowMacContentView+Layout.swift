import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    var captureAccess: (label: String, detail: String, symbolName: String) {
        guard model.connectionState == .connected else {
            return ("UNAVAILABLE", "Recorder runtime becomes available when the local recorder connects.", "bolt.slash")
        }
        switch model.runtimeState {
        case .recording:
            return ("ACTIVE", "Recorder runtime is capturing audio.", "waveform.circle.fill")
        case .paused:
            return ("PAUSED", "Recorder runtime is paused.", "pause.circle")
        case .processing:
            return ("PROCESSING", "Recorder runtime is finishing the current recording.", "arrow.triangle.2.circlepath")
        case .error:
            return ("NEEDS ACTION", model.errorMessage ?? "Recorder runtime needs attention.", "exclamationmark.triangle")
        case .idle, .stopped, .discarded:
            return ("READY", "Recorder runtime is ready to start.", "checkmark.circle")
        }
    }

    func openSystemSettings() {
        guard let settingsURL = NSWorkspace.shared.urlForApplication(
            withBundleIdentifier: "com.apple.systempreferences") else { return }
        NSWorkspace.shared.open(settingsURL)
    }

    func settingsCardTitle(_ card: ScarecrowDesign.SettingsCard) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Image(systemName: card.symbolName)
                .foregroundStyle(Color.scarecrowAccent)
                .accessibilityHidden(true)
            Text(card.title)
                .font(ScarecrowDesign.Typography.section)
                .foregroundStyle(Color.scarecrowTextPrimary)
        }
        .accessibilityElement(children: .combine)
    }

    func chooseRecordingsDirectory() {
        guard model.canChangeRecordingsDirectory,
              !nearby.isTransferActive,
              !ScarecrowMacLibraryLocation.hasEnvironmentOverride() else { return }
        let panel = NSOpenPanel()
        panel.title = "Choose Recording Folder"
        panel.prompt = "Choose Folder"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.canCreateDirectories = true
        panel.directoryURL = recordingsDirectory
        guard panel.runModal() == .OK, let selected = panel.url else { return }
        guard !nearby.isTransferActive else {
            nearby.receiveReceiverStatus(
                "Wait for the current direct transfer to finish before changing folders.")
            return
        }
        do {
            let directory = try ScarecrowMacLibraryLocation.validateAndPersist(selected)
            recordingsDirectory = directory
            shareExporter = ScarecrowMacShareExporter(recordingsDirectory: directory)
            recordings.reconfigure(recordingsDirectory: directory)
            guard nearby.reconfigure(recordingsDirectory: directory) else { return }
            Task { await model.reconfigure(recordingsDirectory: directory) }
        } catch {
            recordings.reportActionError(error.localizedDescription)
        }
    }

    func libraryByteSummary(_ summary: ScarecrowMacLibrarySummary) -> String {
        let known = ByteCountFormatter.string(fromByteCount: summary.totalLocalBytes, countStyle: .file)
        guard summary.unknownSizeCount > 0 else { return known }
        return "\(known) + \(summary.unknownSizeCount) unknown"
    }

    var recorderRecovery: some View {
        HStack(spacing: ScarecrowDesign.Spacing.m) {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(Color.scarecrowError)
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text("Local recorder isn’t available")
                    .font(.headline)
                Text(model.errorMessage ?? "Scarecrow could not connect to the recorder.")
                    .font(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            Spacer()
            Button("Retry") { model.retryConnection() }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
        }
        .padding(12)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 10))
        .accessibilityIdentifier("scarecrow.recorder.recovery")
    }

    var recorderConnectionStatus: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            ProgressView().controlSize(.small)
            Text(model.status)
                .font(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(Color.scarecrowSurface, in: Capsule())
        .accessibilityIdentifier("scarecrow.recorder.reconnecting")
    }

    func recorderActionError(_ message: String) -> some View {
        Label(message, systemImage: "exclamationmark.triangle.fill")
            .font(.caption)
            .foregroundStyle(Color.scarecrowError)
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .background(Color.scarecrowSurface, in: Capsule())
            .accessibilityIdentifier("scarecrow.recorder.action-error")
    }

    func annotationStatusNotice(_ notice: String, isError: Bool) -> some View {
        Label(notice, systemImage: isError ? "exclamationmark.circle.fill" : "checkmark.circle.fill")
            .font(.caption)
            .foregroundStyle(isError ? Color.scarecrowError : Color.scarecrowSuccess)
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .background(Color.scarecrowSurface, in: Capsule())
            .accessibilityIdentifier("scarecrow.annotation.notice")
    }

    func destinationContainer<Content: View>(
        _ destination: ScarecrowDesign.Destination,
        @ViewBuilder content: () -> Content
    ) -> some View {
        ScrollView {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.l) {
                content()
                Spacer(minLength: 0)
            }
            .padding(24)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .accessibilityIdentifier(destination.pageIdentifier)
    }

    var captureUtilityStrip: some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                captureMetricsStrip
                Spacer(minLength: 0)
                captureAnnotationStrip
            }
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                captureMetricsStrip
                captureAnnotationStrip
            }
        }
        .fixedSize(horizontal: false, vertical: true)
    }

    private var captureMetricsStrip: some View {
        HStack(spacing: ScarecrowDesign.Spacing.xl) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                levelGauge(
                    "Mic", symbol: "mic.fill", mutedSymbol: "mic.slash.fill",
                    identifier: "meter-mic", muted: model.micMuted,
                    gain: model.micGain, source: "mic")
                levelGauge(
                    "System", symbol: "speaker.wave.2.fill", mutedSymbol: "speaker.slash.fill",
                    identifier: "meter-system", muted: model.systemMuted,
                    gain: model.systemGain, source: "sys")
            }
            Divider().frame(height: 48)
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                ScarecrowMacCaptureElapsedView(telemetry: model.telemetry)
                ScarecrowMacCaptureWordCountView(telemetry: model.telemetry)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private struct ScarecrowMacCaptureElapsedView: View {
        @ObservedObject var telemetry: ScarecrowMacCaptureTelemetry

        var body: some View {
            Text(ScarecrowMacContentView.formatElapsed(telemetry.elapsed))
                .font(ScarecrowDesign.Typography.metricInline)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .accessibilityIdentifier("capture-elapsed")
        }
    }

    private struct ScarecrowMacCaptureWordCountView: View {
        @ObservedObject var telemetry: ScarecrowMacCaptureTelemetry

        var body: some View {
            Text("\(telemetry.wordCount) words")
                .font(.system(.body, design: .default, weight: .medium))
                .foregroundStyle(Color.scarecrowTextSecondary)
                .accessibilityIdentifier("word-count")
                .frame(minWidth: 80, idealWidth: 120, maxWidth: 160, alignment: .leading)
        }
    }

    private var captureAnnotationStrip: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            ForEach(ScarecrowMacAnnotationCategory.allCases) { category in
                Button {
                    openAnnotationPane(category)
                } label: {
                    VStack(spacing: ScarecrowDesign.Spacing.xs) {
                        Image(systemName: category.symbolName)
                            .font(.system(.headline, design: .default, weight: .medium))
                        Text(category.title)
                            .font(.system(.body, design: .default, weight: .semibold))
                    }
                    .frame(
                        minWidth: 64,
                        minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(category.title)
                .accessibilityIdentifier("annotation-\(category.rawValue)")
                .disabled(model.isAnnotationMutationInFlight)
            }
        }
        .fixedSize(horizontal: true, vertical: false)
    }

    var audioControlStrip: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if let message = model.unsupportedCapabilityMessage {
                Text(message)
                    .font(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.audio-controls.unsupported")
            }
            ViewThatFits(in: .horizontal) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    inputControl
                }
                .fixedSize(horizontal: true, vertical: false)

                VStack(spacing: ScarecrowDesign.Spacing.s) {
                    inputControl
                }
            }
            .frame(maxWidth: .infinity, alignment: .center)
            .disabled(!model.supportsAudioControls || !model.canStop)
            .buttonStyle(ScarecrowMacActionButtonStyle())
            .controlSize(.small)
        }
        .accessibilityIdentifier("scarecrow.audio-controls")
    }

    private var inputControl: some View {
        Menu(model.activeInputLabel) {
            ForEach(model.inputDevices) { device in
                Button(device.name) { model.switchInput(to: device.id) }
            }
        }
        .disabled(!model.canSwitchInput)
        .accessibilityLabel(model.activeInputLabel)
    }

    /// Leading clearance for the standard close/minimize/zoom buttons. The shell
    /// draws flush to the top of the window, so the header's leading edge would
    /// otherwise sit underneath them. The three buttons end around x=68 on macOS.
    static let trafficLightInset: CGFloat = 78
    /// Align the custom sidebar control with the standard traffic-light centers.
    /// The brand row is taller than the titlebar controls, leaving it 12pt low.
    static let trafficLightControlOffset: CGFloat = -12
    static let sidebarWidth: CGFloat = 208
    /// Icon-only rail, the shape Signal and Messages collapse to. Wide enough
    /// for a centered symbol inside the standard hit target, too narrow for a
    /// label -- dragging below `sidebarLabelThreshold` snaps here.
    static let sidebarRailWidth: CGFloat = 64
    /// Under this width a label cannot render without truncating, so the
    /// sidebar drops to icons rather than clipping words.
    static let sidebarLabelThreshold: CGFloat = 150
    static let sidebarMaxWidth: CGFloat = 220

    public struct CaptureLayout: Equatable, Sendable {
        public enum ControlsComposition: Equatable, Sendable {
            case horizontal
            case stacked
        }

        public let controlsComposition: ControlsComposition
    }

    static let horizontalCaptureControlsMinimumWidth: CGFloat = 840

    public static func captureLayout(
        windowWidth: CGFloat,
        sidebarWidth: CGFloat
    ) -> CaptureLayout {
        let workspaceWidth = max(0, windowWidth - sidebarWidth)
        return CaptureLayout(
            controlsComposition: workspaceWidth < horizontalCaptureControlsMinimumWidth
                ? .stacked
                : .horizontal)
    }

    /// Use the host's width proposal as the sole composition input. Child
    /// fitting widths are intentionally absent: they can be inflated by a
    /// fixed annotation pane while the visible window remains narrow.
    public static func captureContentWidth(windowProposal: CGFloat) -> CGFloat {
        max(0, windowProposal)
    }

    /// The stored width resolved into one the sidebar can actually draw.
    static func resolvedSidebarWidth(stored: CGFloat) -> CGFloat {
        if stored < sidebarLabelThreshold { return sidebarRailWidth }
        return min(max(stored, sidebarRailWidth), sidebarMaxWidth)
    }

    /// Inline annotations do not change the user's sidebar preference.
    static func showsSidebar(expanded: Bool) -> Bool {
        return expanded
    }

    /// Width of the transcript's time column. Sized for "H:MM:SS" in the
    /// monospaced caption face, which is the widest label it ever holds.
    static let transcriptTimeColumnWidth: CGFloat = 62

    /// The system-message column is a metadata gutter, not a speech lane -- it
    /// carries segment banners and event notices, and is empty for most of a
    /// session. An equal share left it blank while the two speech columns
    /// wrapped early. Fixed rather than content-sized so the pinned header above
    /// the scroll view stays aligned with the rows below it.
    static let transcriptEventColumnWidth: CGFloat = 168

    static let transcriptColumnSpacing = ScarecrowDesign.Spacing.m
    /// Compact row separation preserves the transcript's continuous reading
    /// rhythm without turning adjacent timestamp buckets into card rows.
    static let transcriptRowSpacing: CGFloat = 3

    struct ScarecrowTranscriptBottomFrameKey: PreferenceKey {
        nonisolated(unsafe) static var defaultValue: CGRect = .zero
        static func reduce(value: inout CGRect, nextValue: () -> CGRect) {
            value = nextValue()
        }
    }

    struct ScarecrowTranscriptViewportHeightKey: PreferenceKey {
        nonisolated(unsafe) static var defaultValue: CGFloat = .zero
        static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
            value = nextValue()
        }
    }

}
