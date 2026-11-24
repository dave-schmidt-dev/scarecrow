import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    /// The Settings Access card's recorder row. It is the Capture header's badge, not a second
    /// derivation: `recorderAccess` follows the Start gate, so this row can never read READY
    /// (or MIC ONLY or CONNECTED) while Start is off.
    var captureAccess: ScarecrowRecorderAccess { recorderAccess }

    func openSystemSettings() {
        ScarecrowMacSystemSettings.openSettingsApp()
    }

    func settingsCardTitle(_ card: ScarecrowDesign.SettingsCard) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Image(systemName: card.symbolName)
                .foregroundStyle(Color.scarecrowAccent)
                .accessibilityHidden(true)
            Text(card.title)
                .scarecrowFont(ScarecrowFont.section)
                .foregroundStyle(Color.scarecrowTextPrimary)
        }
        .accessibilityElement(children: .combine)
        .accessibilityAddTraits(.isHeader)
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
        guard selected.standardizedFileURL != recordingsDirectory.standardizedFileURL else { return }
        guard !nearby.isTransferActive else {
            nearby.receiveReceiverStatus(
                "Wait for the current direct transfer to finish before changing folders.")
            return
        }
        Task { @MainActor in
            do {
                let directory = try ScarecrowMacLibraryLocation.validate(selected)
                guard await audioImport.prepareForRootChange() else { return }
                guard !nearby.isTransferActive else {
                    nearby.receiveReceiverStatus(
                        "Wait for the current direct transfer to finish before changing folders.")
                    return
                }
                let quota = ScarecrowMacImportQuota(recordingsDirectory: directory)
                guard nearby.reconfigure(recordingsDirectory: directory, importQuota: quota) else { return }
                ScarecrowMacLibraryLocation.persist(directory)
                importQuota = quota
                audioImport.reconfigure(recordingsRoot: directory, quota: quota)
                recordingsDirectory = directory
                shareExporter = ScarecrowMacShareExporter(recordingsDirectory: directory)
                recordings.reconfigure(recordingsDirectory: directory)
                libraryDetail.reconfigure(client: ScarecrowRecordingDocumentClient(bridge: model.bridge, recordingsDirectory: directory))
                Task { await libraryDetail.select(nil) }
                await model.reconfigure(recordingsDirectory: directory)
            } catch {
                recordings.reportActionError(error.localizedDescription)
            }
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
                    .scarecrowFont(.headline)
                Text(model.errorMessage ?? "Scarecrow could not connect to the recorder.")
                    .scarecrowFont(.caption)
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
            ScarecrowMotifView(motif: .loadingWheatGrowth, size: 20, isDecorative: true)
            Text(recorderProgressLine)
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(Color.scarecrowSurface, in: Capsule())
        .accessibilityIdentifier("scarecrow.recorder.reconnecting")
    }

    func recorderActionError(_ message: String) -> some View {
        Label(message, systemImage: "exclamationmark.triangle.fill")
            .scarecrowFont(.caption)
            .foregroundStyle(Color.scarecrowError)
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .background(Color.scarecrowSurface, in: Capsule())
            .accessibilityIdentifier("scarecrow.recorder.action-error")
    }

    func annotationStatusNotice(_ notice: String, isError: Bool) -> some View {
        Label(notice, systemImage: isError ? "exclamationmark.circle.fill" : "checkmark.circle.fill")
            .scarecrowFont(.caption)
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
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier(destination.pageIdentifier)
    }

    /// Capture keeps the live summary on its trailing edge except while the
    /// generated summary owns the review surface; other destinations never compose it.
    @ViewBuilder
    var captureDestination: some View {
        HStack(spacing: 0) {
            captureScreen
            if !model.reviewTimedOut && model.pendingDecision?.isReview != true {
                liveSummaryTrailingColumn
            }
        }
    }

    /// Flat candidates let the outer proposal test complete, untruncated labels
    /// before compacting. Nested fit containers would measure their first ideal
    /// candidate and could move actions down before trying the available width.
    var captureUtilityStrip: some View {
        ViewThatFits(in: .horizontal) {
            captureAnnotationRow(compact: false)
            captureAnnotationRow(compact: true)
            captureStackedAnnotations(menuOnly: false)
            captureStackedAnnotations(menuOnly: true)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .fixedSize(horizontal: false, vertical: true)
    }

    private func captureStackedAnnotations(menuOnly: Bool) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if menuOnly {
                captureActionsMenu(includesAnnotations: true)
            } else {
                annotationButtons(includesParticipants: false)
            }
            if model.canResume || model.runtimeState == .processing {
                HStack(spacing: ScarecrowDesign.Spacing.m) {
                    Spacer(minLength: 0)
                    recordingTerminalActions
                        .fixedSize(horizontal: true, vertical: false)
                }
            }
        }
    }

    private func captureAnnotationRow(compact: Bool) -> some View {
        HStack(alignment: .center, spacing: ScarecrowDesign.Spacing.m) {
            annotationButtons(includesParticipants: !compact)
            Spacer(minLength: 0)
            if model.canResume || model.runtimeState == .processing {
                recordingTerminalActions
                    .fixedSize(horizontal: true, vertical: false)
            }
        }
    }

    /// Keep both full-size meters and status visible when their combined
    /// horizontal minimum exceeds the padded Capture proposal.
    var captureMetricsStrip: some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: ScarecrowDesign.Spacing.xl) {
                captureLevelMeters
                Divider().frame(height: 48)
                captureSessionMetrics
            }
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                captureLevelMeters
                captureSessionMetrics
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var captureLevelMeters: some View {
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
    }

    private var captureSessionMetrics: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            if !model.effectiveSessionName.isEmpty {
                Text(model.effectiveSessionName)
                    .scarecrowFont(.system(.headline, design: .default, weight: .semibold))
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .lineLimit(1)
                    .truncationMode(.tail)
                    .accessibilityIdentifier("scarecrow.capture.name")
            }
            ScarecrowMacCaptureElapsedView(telemetry: model.telemetry)
            ScarecrowMacCaptureWordCountView(telemetry: model.telemetry)
        }
    }

    private struct ScarecrowMacCaptureElapsedView: View {
        @ObservedObject var telemetry: ScarecrowMacCaptureTelemetry

        var body: some View {
            Text(ScarecrowMacContentView.formatElapsed(telemetry.elapsed))
                .scarecrowFont(ScarecrowFont.metricInline)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .accessibilityIdentifier("capture-elapsed")
        }
    }

    private struct ScarecrowMacCaptureWordCountView: View {
        @ObservedObject var telemetry: ScarecrowMacCaptureTelemetry

        var body: some View {
            Text("\(telemetry.wordCount) words")
                .scarecrowFont(.system(.body, design: .default, weight: .medium))
                .foregroundStyle(Color.scarecrowTextSecondary)
                .accessibilityIdentifier("word-count")
                .frame(minWidth: 80, idealWidth: 120, maxWidth: 160, alignment: .leading)
        }
    }

    var captureAnnotationStrip: some View {
        annotationButtons(includesParticipants: true)
    }

    private func annotationButtons(includesParticipants: Bool) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            ForEach(ScarecrowMacAnnotationCategory.allCases.filter { includesParticipants || $0 != .speakers }) { category in
                let seriesModel = model.priorContextModel.seriesModel
                let selectedSeriesCaption = category == .context
                    ? seriesModel.contextSeriesCaption : nil
                Button {
                    openAnnotationPane(category)
                } label: {
                    VStack(spacing: ScarecrowDesign.Spacing.xs) {
                        Image(systemName: category.symbolName)
                            .scarecrowFont(.system(.headline, design: .default, weight: .medium))
                        HStack(spacing: ScarecrowDesign.Spacing.xs) {
                            Text(category.title)
                                .fixedSize(horizontal: true, vertical: false)
                                .scarecrowFont(.system(.body, design: .default, weight: .semibold))
                            if let selectedSeriesCaption {
                                Text(selectedSeriesCaption)
                                    .scarecrowFont(.system(.caption2, design: .default, weight: .medium))
                                    .foregroundStyle(Color.scarecrowTextMuted)
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                                    .frame(maxWidth: 96, alignment: .leading)
                                    .accessibilityIdentifier("scarecrow.context.selectedSeries")
                            }
                        }
                    }
                    .frame(
                        minWidth: 64,
                        minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(
                    category == .context ? seriesModel.contextAccessibilityLabel : category.title)
                .accessibilityIdentifier("annotation-\(category.rawValue)")
                .disabled(model.isAnnotationMutationInFlight)
            }
            if !includesParticipants {
                captureActionsMenu(includesAnnotations: false)
            }
        }
        .fixedSize(horizontal: true, vertical: false)
    }

    private func captureActionsMenu(includesAnnotations: Bool) -> some View {
        Menu {
            if includesAnnotations {
                ForEach(ScarecrowMacAnnotationCategory.allCases.filter { $0 != .speakers }) { category in
                    Button {
                        openAnnotationPane(category)
                    } label: {
                        Label(category.title, systemImage: category.symbolName)
                    }
                    .accessibilityIdentifier("annotation-\(category.rawValue)")
                }
            }
            Button {
                openAnnotationPane(.speakers)
            } label: {
                Label("Participants", systemImage: ScarecrowMacAnnotationCategory.speakers.symbolName)
            }
            .accessibilityIdentifier("capture-actions.participants")
        } label: {
            Image(systemName: "ellipsis")
                .scarecrowFont(.system(.headline, design: .default, weight: .medium))
                .frame(
                    minWidth: ScarecrowDesign.Metrics.minimumHitTarget,
                    minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                .contentShape(Rectangle())
        }
        .menuStyle(.button)
        .buttonStyle(.plain)
        .menuIndicator(.hidden)
        .disabled(model.isAnnotationMutationInFlight)
        .help("Capture actions")
        .accessibilityLabel("Capture actions")
        .accessibilityIdentifier("capture-actions.menu")
    }

    var audioControlStrip: some View {
        audioControlsEntry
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

    /// One annotation category's minimum width at the original Capture floor.
    static let captureAnnotationButtonMinimumWidth: CGFloat = 64

    /// Preserve Capture's 352pt transcript reading floor when controls move into
    /// the secondary menu; compact controls do not narrow the transcript.
    static let captureMinimumWidth: CGFloat =
        CGFloat(ScarecrowMacAnnotationCategory.allCases.count)
            * captureAnnotationButtonMinimumWidth
            + CGFloat(ScarecrowMacAnnotationCategory.allCases.count - 1)
            * CGFloat(ScarecrowDesign.Spacing.s)

    /// The rail the summary collapses to when hidden or out of room.
    static let liveSummaryRailWidth: CGFloat = 28
    /// The draggable divider between the workspace and the summary.
    static let liveSummaryHandleWidth: CGFloat = 8
    static let liveSummaryMinimumWidth: CGFloat = 260
    static let liveSummaryMaximumWidth: CGFloat = 520
    static let liveSummaryDefaultWidth: CGFloat = 320

    /// Resolves the persisted summary width against the room Capture can
    /// spare. The summary shows its rail when collapsed or when even the
    /// minimum width would push the workspace below `captureMinimumWidth`.
    public static func liveSummaryPanelWidth(
        windowWidth: CGFloat,
        sidebarWidth: CGFloat,
        stored: CGFloat,
        collapsed: Bool
    ) -> CGFloat {
        guard !collapsed else { return liveSummaryRailWidth }
        let available = liveSummaryAvailableWidth(windowWidth: windowWidth, sidebarWidth: sidebarWidth)
        guard available >= liveSummaryMinimumWidth else { return liveSummaryRailWidth }
        return min(max(stored, liveSummaryMinimumWidth), min(liveSummaryMaximumWidth, available))
    }

    /// The widest the summary may be dragged while expanded. The rail is the
    /// only presentation when no room remains.
    static func liveSummaryPanelMaximumWidth(windowWidth: CGFloat, sidebarWidth: CGFloat) -> CGFloat {
        let available = liveSummaryAvailableWidth(windowWidth: windowWidth, sidebarWidth: sidebarWidth)
        return min(liveSummaryMaximumWidth, max(liveSummaryMinimumWidth, available))
    }

    /// Workspace left for the summary after the sidebar divider, its own drag
    /// handle and Capture's floor are accounted for.
    private static func liveSummaryAvailableWidth(windowWidth: CGFloat, sidebarWidth: CGFloat) -> CGFloat {
        windowWidth - sidebarWidth - 1 - liveSummaryHandleWidth - captureMinimumWidth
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

    /// The width a sidebar divider drag is at after `translation` points of
    /// travel from `start`, clamped to the rail and the maximum but never
    /// snapped: crossing the label threshold must not move the sidebar under a
    /// cursor that is still travelling.
    static func liveSidebarDragWidth(start: CGFloat, translation: CGFloat) -> CGFloat {
        min(max(start + translation, sidebarRailWidth), sidebarMaxWidth)
    }

    /// The width the sidebar draws. While a drag is in flight (`dragging`) the
    /// live, unsnapped width wins; otherwise the stored width resolves, snapping
    /// to the rail below the label threshold. Reading the snapped width during
    /// a drag made the sidebar flutter (fixed in 1bf5a81).
    static func drawnSidebarWidth(stored: CGFloat, dragging: CGFloat?) -> CGFloat {
        if let dragging { return min(max(dragging, sidebarRailWidth), sidebarMaxWidth) }
        return resolvedSidebarWidth(stored: stored)
    }

    /// The width a released drag rests at: the rail below the label threshold,
    /// the dragged width otherwise. Snapping belongs here, never mid-gesture.
    static func releasedSidebarWidth(finished: CGFloat) -> CGFloat {
        finished < sidebarLabelThreshold ? sidebarRailWidth : finished
    }

    /// Width the header toggle moves to: the rail when labels show, otherwise
    /// the last labeled width (never narrower than the label threshold).
    static func toggledSidebarWidth(current: CGFloat, lastLabeled: CGFloat) -> CGFloat {
        if current >= sidebarLabelThreshold { return sidebarRailWidth }
        return min(max(lastLabeled, sidebarLabelThreshold), sidebarMaxWidth)
    }

    /// "0.4.1 (7)" from a bundle's Info.plist, so a walkthrough names the build under test.
    static func versionLabel(info: [String: Any]?) -> String {
        let version = info?["CFBundleShortVersionString"] as? String ?? "?"
        guard let build = info?["CFBundleVersion"] as? String, !build.isEmpty else { return version }
        return "\(version) (\(build))"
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
