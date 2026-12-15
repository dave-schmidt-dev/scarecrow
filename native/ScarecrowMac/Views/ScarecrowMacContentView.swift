import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

public struct ScarecrowMacContentView: View {
    enum CaptureFocusTarget: Hashable {
        case startAction
        case captureNavigation
        case otherNavigation(ScarecrowDesign.Destination)
        case summaryResize
    }

    static func initialCaptureFocusTarget(canStart: Bool) -> CaptureFocusTarget {
        canStart ? .startAction : .captureNavigation
    }

    static func navigationFocusTarget(for destination: ScarecrowDesign.Destination) -> CaptureFocusTarget {
        destination == .capture ? .captureNavigation : .otherNavigation(destination)
    }

    static let availableDestinations = ScarecrowDesign.Destination.allCases
    /// Exposed for contract tests so both native shells keep one Settings order.
    public static let settingsCards = ScarecrowDesign.settingsCards
    public static let settingsContentMaxWidth: CGFloat = 660
    public static let artifactViewerFooterIdentifier =
        "scarecrow.artifact-viewer.footer"
    public static let artifactViewerDismissIdentifier =
        "scarecrow.artifact-viewer.footer.done"
    public static let systemAudioPermissionGuidance =
        "macOS requests System Audio Recording when the first tap-backed recording starts."
    public static func artifactButtonIdentifier(
        sessionID: String,
        kind: ScarecrowMacRecordingRow.Artifact.Kind
    ) -> String {
        "scarecrow.recording.\(sessionID).artifact.\(kind.rawValue)"
    }

    public static func artifactButtonAccessibilityLabel(
        sessionID: String,
        kind: ScarecrowMacRecordingRow.Artifact.Kind
    ) -> String {
        "Open \(kind.rawValue) for \(sessionID)"
    }

    @ObservedObject var model: ScarecrowLocalRecorderViewModel
    @StateObject var nearby: ScarecrowMacNearbyViewModel
    @StateObject var componentsModel: ScarecrowModelsViewModel
    @StateObject var recordings: ScarecrowMacRecordingsViewModel
    @StateObject var libraryDetail: ScarecrowRecordingDetailViewModel
    @StateObject var audioImport: ScarecrowMacAudioImportViewModel
    @State var importQuota: ScarecrowMacImportQuota
    @State var phoneProcessingAdmission: ScarecrowPhoneProcessingAdmission?
    private var loadsLibraryAtLaunch = false
    @Environment(\.undoManager) private var undoManager
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.accessibilityReduceMotion) var reduceMotion
    @State var confirmsDiscard = false
    /// Processing details can be hidden until the next run.
    @State var isProcessingStepsPanelHidden = false
    @FocusState var captureFocusTarget: CaptureFocusTarget?
    @State var pendingPairingRemoval: ScarecrowPairingRemoval?
    @State var selection: ScarecrowDesign.Destination? = .capture
    @StateObject var metadataEditor = ScarecrowMacMetadataEditor()
    @State var sharedAudio: ScarecrowMacSharePayload?
    @State var annotationPane = ScarecrowMacAnnotationPaneState()
    @State var selectedAnnotationID: UUID?
    @State var annotationDraft = ""
    /// The Participants draft; the other categories draft in `annotationDraft`.
    @State var participantRows = ScarecrowParticipantRows()
    @State var draftCategory: ScarecrowMacAnnotationCategory?
    @State var confirmsAnnotationDelete = false
    @State var showsInactiveAnnotationAlert = false
    @State var artifactViewer: ScarecrowMacArtifactViewerSelection?
    @State var recordingsDirectory: URL
    @State var shareExporter: ScarecrowMacShareExporter
    @State var liveTranscriptBottomSentinelFrame: CGRect = .zero
    @State var liveTranscriptViewportHeight: CGFloat = .zero
    /// Layout emits a transient off-screen sentinel while a programmatic
    /// scroll is settling. Ignore that frame so appends do not look like a
    /// manual scroll-away gesture.
    /// True between the transcript scroll view's live-scroll start and end
    /// notifications, i.e. while the owner (not our scrollTo) is scrolling.
    @State var liveTranscriptUserIsScrolling = false
    /// The window's actual content width. The root `GeometryReader` receives
    /// the hosting window's proposal before the sidebar, pane, or editor can
    /// contribute an intrinsic width. Start from the minimum supported width
    /// so the first frame is conservative until the proposal arrives.
    @State var captureContentWidth: CGFloat = 720
    @State var speakerEditor: ScarecrowSpeakerPopoverViewModel?
    @AppStorage(ScarecrowMacTextSize.userDefaultsKey)
    var textSizeRawValue = ScarecrowMacTextSize.defaultChoice.rawValue
    /// The Settings task the owner last used. Persisting it means returning to
    /// Settings resumes the same pane instead of resetting the task list.
    @AppStorage(ScarecrowSettingsSection.storageKey)
    var settingsSectionRawValue = ScarecrowSettingsSection.defaultSection.rawValue
    /// Long-lived Voices and People state, so unsent drafts survive a Settings
    /// task change or a trip through Capture or Recordings.
    @State var showsUnavailableClipSource = false
    @StateObject var settingsVoiceModels: ScarecrowSettingsVoiceModels
    /// The sidebar is always visible. Its stored width is remembered across
    /// launches; below the label threshold it resolves to the icon rail.
    /// Dragging the divider and the header toggle both write it.
    @AppStorage("ScarecrowMacSidebarWidth")
    var storedSidebarWidth: Double = Double(ScarecrowMacContentView.sidebarRailWidth)
    /// The last width that showed labels, restored when the toggle leaves the rail.
    @AppStorage("ScarecrowMacSidebarLabeledWidth")
    var labeledSidebarWidth: Double = Double(ScarecrowMacContentView.sidebarWidth)
    /// The live summary's persisted width and collapsed choice. Both are
    /// resolved against the room Capture has left on every draw.
    @AppStorage("ScarecrowMacLiveSummaryWidth")
    var storedLiveSummaryWidth: Double = 320
    @AppStorage("ScarecrowMacLiveSummaryCollapsed")
    var isLiveSummaryCollapsed = false
    @AppStorage(ScarecrowTrailingPane.storageKey)
    var storedTrailingPane = ScarecrowTrailingPane.summary.rawValue
    @State var sidebarDragStartWidth: CGFloat?
    /// The live width while a drag is in flight. A drag must not read the
    /// snapped width: `resolvedSidebarWidth(stored:)` collapses to the rail the
    /// moment the width crosses below the label threshold, which would jump the
    /// sidebar to 64pt under a cursor still at 149 and then bounce it back on
    /// the next delta. Snapping belongs at release, not during the gesture.
    @State var sidebarDragWidth: CGFloat?
    /// Guards the cursor push/pop pair. An unmatched push leaves the resize
    /// cursor stuck across the whole window, and hiding the sidebar while the
    /// pointer rests on the handle suppresses the exit event that would balance
    /// it -- the container stops hit-testing before SwiftUI reports the exit.
    @State var isHoveringSidebarHandle = false

    var resolvedSidebarWidth: CGFloat {
        Self.drawnSidebarWidth(stored: CGFloat(storedSidebarWidth), dragging: sidebarDragWidth)
    }

    /// Labels render only when the sidebar is wide enough to hold them.
    var showsSidebarLabels: Bool {
        resolvedSidebarWidth >= Self.sidebarLabelThreshold
    }

    /// The header's leading column tracks the sidebar only while labels show.
    /// At rail width the column would sit under the traffic lights, so it keeps
    /// the collapsed geometry and its divider hides -- the same treatment the
    /// fully hidden sidebar already uses, so no border jogs against the rail.
    var sidebarHeaderColumnWidth: CGFloat {
        showsSidebarLabels
            ? resolvedSidebarWidth
            : ScarecrowMacContentView.trafficLightInset + 30
    }

    /// The live summary's drawn width, after the persisted width, the
    /// collapsed choice and Capture's floor are all applied.
    var effectiveLiveSummaryWidth: CGFloat {
        Self.liveSummaryPanelWidth(
            windowWidth: captureContentWidth,
            sidebarWidth: resolvedSidebarWidth + 1,
            stored: CGFloat(storedLiveSummaryWidth),
            collapsed: isLiveSummaryCollapsed)
    }

    /// True when the summary shows its rail: explicitly collapsed, or when no
    /// room remains for even its minimum width.
    var isLiveSummaryRail: Bool {
        isLiveSummaryCollapsed || effectiveLiveSummaryWidth <= Self.liveSummaryRailWidth
    }

    var isTrailingPaneColumnComposed: Bool {
        (selection ?? .capture) == .capture
            && !model.reviewTimedOut
            && model.pendingDecision?.isReview != true
    }

    var isAgendaPaneVisible: Bool {
        isTrailingPaneColumnComposed
            && !isLiveSummaryRail
            && ScarecrowTrailingPane(rawValue: storedTrailingPane) == .agenda
    }

    /// The widest the summary may be dragged while it is expanded.
    var liveSummaryMaximumAvailableWidth: CGFloat {
        Self.liveSummaryPanelMaximumWidth(
            windowWidth: captureContentWidth,
            sidebarWidth: resolvedSidebarWidth + 1)
    }

    /// `loadsLibraryAtLaunch` is the app's own window: it reads the library on
    /// appear so an interrupted recording raises the recovery banner.
    public init(model: ScarecrowLocalRecorderViewModel, recordingsDirectory: URL? = nil,
                loadsLibraryAtLaunch: Bool = false) {
        self.init(model: model, recordingsDirectory: recordingsDirectory,
                  componentClient: ScarecrowBridgeComponentObservationClient(bridge: model.bridge),
                  selectionClient: ScarecrowBridgeGGUFSelectionClient(bridge: model.bridge),
                  summaryTemplateClient: ScarecrowBridgeSummaryTemplateClient(bridge: model.bridge),
                  connectionClient: ScarecrowBridgeModelConnectionClient(bridge: model.bridge),
                  transcriptionClient: ScarecrowBridgeTranscriptionModelClient(bridge: model.bridge))
        self.loadsLibraryAtLaunch = loadsLibraryAtLaunch
    }

    /// The standalone observation client is independent of capture and device routing.
    init(model: ScarecrowLocalRecorderViewModel, recordingsDirectory: URL? = nil,
         componentClient: any ScarecrowComponentServing,
         configuredComponents: [ScarecrowComponentRole: ScarecrowComponentIdentity] = [:],
         selectionClient: (any ScarecrowGGUFSelectionServing)? = nil,
         summaryTemplateClient: (any ScarecrowSummaryTemplateServing)? = nil,
         connectionClient: (any ScarecrowModelConnectionServing)? = nil,
         transcriptionClient: (any ScarecrowTranscriptionModelServing)? = nil,
         componentDraftStorage: UserDefaults? = .standard,
         nearbyModel: ScarecrowMacNearbyViewModel? = nil,
         recordingsModel: ScarecrowMacRecordingsViewModel? = nil,
         initialDestination: ScarecrowDesign.Destination = .capture,
         settingsVoiceModels: ScarecrowSettingsVoiceModels? = nil) {
        self.model = model
        _selection = State(initialValue: initialDestination)
        _settingsVoiceModels = StateObject(wrappedValue:
            settingsVoiceModels ?? ScarecrowSettingsVoiceModels(bridge: model.bridge))
        _componentsModel = StateObject(wrappedValue: ScarecrowModelsViewModel(
            client: componentClient, configured: configuredComponents, selectionClient: selectionClient,
            summaryTemplateClient: summaryTemplateClient, connectionClient: connectionClient,
            transcriptionClient: transcriptionClient,
            selectionDeadline: 30, draftStorage: componentDraftStorage))
        let directory = (recordingsDirectory ?? ScarecrowMacLibraryLocation.resolve()).standardizedFileURL
        _recordingsDirectory = State(initialValue: directory)
        _shareExporter = State(initialValue: ScarecrowMacShareExporter(recordingsDirectory: directory))
        let recordingsModel = recordingsModel ?? ScarecrowMacRecordingsViewModel(recordingsDirectory: directory)
        _recordings = StateObject(wrappedValue: recordingsModel)
        let quota = nearbyModel?.importQuota ?? ScarecrowMacImportQuota(recordingsDirectory: directory)
        _importQuota = State(initialValue: quota)
        _audioImport = StateObject(wrappedValue: ScarecrowMacAudioImportViewModel(
            bridge: model.bridge,
            recordingsRoot: directory,
            quota: quota,
            refreshLibrary: { [weak recordingsModel] in recordingsModel?.refresh() }
        ))
        _libraryDetail = StateObject(wrappedValue: ScarecrowRecordingDetailViewModel(
            client: ScarecrowRecordingDocumentClient(bridge: model.bridge, recordingsDirectory: directory)))
        let admission = ScarecrowPhoneProcessingAdmission(recordingsDirectory: directory) { name, payload in
            let response = try await model.bridge.sendDocumentCommand(name: name, payload: payload)
            guard response.ok else {
                throw ScarecrowBridgeClientError.commandFailed(
                    response.error ?? "Phone import command failed.",
                    code: response.errorCode ?? "phone_import_failed")
            }
            return response.payloadDictionary
        }
        _phoneProcessingAdmission = State(initialValue: admission)
        _nearby = StateObject(wrappedValue: nearbyModel ?? ScarecrowMacNearbyViewModel(
            recordingsDirectory: directory,
            importQuota: quota,
            onRecordingCommitted: { [weak recordingsModel] in recordingsModel?.refresh() },
            onImportPublished: { [admission] result in
                if let pairID = result.pairID, !pairID.isEmpty {
                    admission.notePublished(pairID: pairID, result: result)
                }
                recordingsModel.refresh()
            },
            resultPages: ScarecrowMacBridgeResultPageProvider(bridge: model.bridge)
        ))
        admission.reconcileOnStartup()
    }

    public var body: some View {
        GeometryReader { geometry in
            let proposedWidth = Self.captureContentWidth(windowProposal: geometry.size.width)
            VStack(spacing: 0) {
                destinationSwitcher
                HStack(spacing: 0) {
                    HStack(spacing: 0) {
                        destinationSidebar
                        Rectangle()
                            .fill(Color.scarecrowBorder)
                            .frame(width: 1)
                            .overlay(sidebarResizeHandle)
                    }
                    .frame(width: resolvedSidebarWidth + 1)
                    .clipped()

                    Group {
                        switch selection ?? .capture {
                        case .capture: captureDestination
                        case .recordings: recordingsScreen
                        case .settings: settingsScreen
                        }
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                }
                .animation(ScarecrowDesign.Motion.sidebar(reduceMotion: reduceMotion), value: resolvedSidebarWidth)
            }
            // Keep every destination inside the hosting window's proposal.
            // Intrinsic control/editor widths must not expand this proposal
            // beyond the content the user can actually see.
            .frame(
                width: proposedWidth,
                height: geometry.size.height,
                alignment: .topLeading)
            .clipped()
            .sheet(isPresented: Binding(
                get: { metadataEditor.isPresented },
                set: { if !$0 { metadataEditor.close() } }
            )) {
                metadataEditorSheet
                    .onAppear {
                        metadataEditor.presentationStarted()
                        recordings.clearMetadataSaveError()
                    }
            }
            .onAppear { captureContentWidth = proposedWidth }
            .onChange(of: geometry.size.width) { _, width in
                captureContentWidth = Self.captureContentWidth(windowProposal: width)
            }
        }
        .background(Color.scarecrowBackground.ignoresSafeArea())
        .ignoresSafeArea(.container, edges: .top)
        .preferredColorScheme(.dark)
        .scarecrowFont(.body)
        .environment(\.scarecrowTextScale, textSize.scaleFactor)
        .defaultFocus(
            $captureFocusTarget,
            Self.initialCaptureFocusTarget(canStart: model.canStart),
            priority: .automatic)
        .frame(minWidth: 720, minHeight: 620)
        .task {
            if loadsLibraryAtLaunch { recordings.refresh() }
            await model.connect()
        }
        .onChange(of: isAgendaPaneVisible, initial: true) { _, visible in
            model.setAgendaPaneVisible(visible)
        }
        .onChange(of: scenePhase, initial: true) { _, phase in
            nearby.setForegroundEligible(phase == .active)
            if phase == .active { model.refreshMicrophonePermission() }
        }
        // scenePhase stays .active while the user is away in System Settings,
        // so returning to the app is what re-reads microphone access.
        .onReceive(NotificationCenter.default.publisher(
            for: NSApplication.didBecomeActiveNotification)) { _ in
            model.refreshMicrophonePermission()
        }
        .onChange(of: model.runtimeState) { previous, state in
            let startsFreshSession = state == .recording
                && previous != .recording
                && previous != .paused
            if startsFreshSession
                || state == .processing
                || [.idle, .stopped, .discarded].contains(state)
            {
                resetAnnotationPaneForSessionBoundary(startsFreshSession: startsFreshSession)
            }
            // A new recording outranks landing on the last one.
            if startsFreshSession { recordings.cancelOpenRequest(); recordings.cancelAutomaticTitles() }
        }
        .onChange(of: model.legacyRecoveryNotice) { previous, notice in
            if (previous == nil) != (notice == nil) { recordings.refresh() }
        }
        .onReceive(model.audioRepairs) { event in
            Task { await recordings.applyBridgeEvent(event) }
        }
        .onChange(of: model.pipelineFinishedRevision) { _, _ in
            // Refresh the catalog without moving the owner's current destination.
            recordings.refresh()
            recordings.automaticTitle(afterCompletion: model.finishedRecordingAddress,
                                      bridge: model.bridge, preferences: model.recordingDefaultsStore)
        }
        .overlay(alignment: .bottomTrailing) {
            if let status = recordings.automaticTitleStatus {
                Text(status).scarecrowFont(.caption).padding(ScarecrowDesign.Spacing.s)
                    .background(Color.scarecrowBackground)
                    .accessibilityIdentifier("scarecrow.automatic-title.status")
            }
        }
        .onChange(of: recordings.automaticTitleUndo) { _, value in
            if let value {
                undoManager?.registerUndo(withTarget: recordings) { target in
                    Task { @MainActor in await target.undoAutomaticTitle(value) }
                }
                undoManager?.setActionName("Automatic Recording Title")
            }
        }
        .onChange(of: recordings.openRequest) { _, request in
            if request != nil { selection = .recordings }
        }
        // Going somewhere else before the catalog answers withdraws the landing.
        .onChange(of: selection) { _, _ in recordings.cancelPendingOpen() }
        .onChange(of: recordings.isRefreshing) { wasRefreshing, isRefreshing in
            if wasRefreshing && !isRefreshing && recordings.errorMessage == nil {
                reconcileLegacyRecoveryNotice()
            }
        }
        .alert(
            model.runtimeState == .processing
                ? "Discard this saved recording?"
                : "Discard this recording?",
            isPresented: $confirmsDiscard
        ) {
            Button("Keep Recording", role: .cancel) {}
            Button("Discard Recording", role: .destructive) { model.discard() }
        } message: {
            Text("The local session will be moved to Scarecrow’s discarded recordings and cannot be resumed.")
        }
        .sheet(item: $sharedAudio) { payload in
            VStack(spacing: ScarecrowDesign.Spacing.l) {
                Text("Share Audio").scarecrowFont(.headline)
                ShareLink(item: payload.url) { Label("Open Share Sheet", systemImage: "square.and.arrow.up") }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                Button("Done") { sharedAudio = nil }
            }
            .padding(24)
        }
        .alert("Start a recording", isPresented: $showsInactiveAnnotationAlert) {
            Button("OK", role: .cancel) {}
        } message: {
            Text("Annotations are attached to the active recording.")
        }
        .alert("Delete annotation?", isPresented: $confirmsAnnotationDelete) {
            Button("Keep", role: .cancel) {}
            Button("Delete", role: .destructive) { deleteSelectedAnnotation() }
        } message: {
            Text("This removes the item from the active session after the recorder confirms it.")
        }
        .sheet(item: $artifactViewer) { selection in
            ScarecrowMacArtifactViewer(
                selection: selection,
                loader: ScarecrowMacArtifactLoader(
                    recordingsDirectory: recordingsDirectory))
        }
    }

    private var metadataEditorSheet: some View {
        let isTitle = metadataEditor.field == .title
        let row = metadataEditor.row
        let saving = row.map { recordings.metadataSavingSessionID == $0.id } ?? false
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            Text(isTitle ? "Rename Recording" : "Edit Recording Details")
                .scarecrowFont(.headline).foregroundStyle(Color.scarecrowTextPrimary)
            Group {
                if isTitle {
                    TextField("Recording title", text: $metadataEditor.draft)
                        .accessibilityIdentifier("scarecrow.recording.metadata.field")
                } else {
                    TextField("Recording details", text: $metadataEditor.draft, axis: .vertical)
                        .lineLimit(3...6)
                        .accessibilityIdentifier("scarecrow.recording.metadata.field")
                }
            }
            .textFieldStyle(.roundedBorder)
            if let error = recordings.metadataSaveError {
                Text(error).scarecrowFont(.caption).foregroundStyle(Color.scarecrowError)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.recording.metadata.error")
            }
            if saving { ProgressView("Saving recording details…").scarecrowFont(.caption) }
            HStack {
                Spacer()
                Button("Cancel", role: .cancel) { metadataEditor.close() }
                    .buttonStyle(ScarecrowMacActionButtonStyle()).disabled(saving)
                Button("Save") { Task { await metadataEditor.save(using: recordings) } }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                    .disabled(saving || row == nil)
                    .accessibilityIdentifier("scarecrow.recording.metadata.save")
            }
        }
        .padding(ScarecrowDesign.Spacing.l)
        .frame(minWidth: 360, idealWidth: 420, maxWidth: 520)
        .interactiveDismissDisabled(saving)
    }

    private func reconcileLegacyRecoveryNotice() {
        guard let notice = ScarecrowLegacyRecoveryNotice.catalogNotice(for: recordings.rows) else {
            if let previous = model.legacyRecoveryNotice {
                model.clearRecorderNotice(matching: .legacyRecovery(previous))
            }
            model.legacyRecoveryNotice = nil
            return
        }
        guard model.legacyRecoveryNotice != notice else { return }
        if let previous = model.legacyRecoveryNotice {
            let previousNotice = ScarecrowRecorderNotice.legacyRecovery(previous)
            if model.recorderNotice == previousNotice {
                model.setRecorderNotice(.legacyRecovery(notice))
            }
        }
        model.legacyRecoveryNotice = notice
    }
}
