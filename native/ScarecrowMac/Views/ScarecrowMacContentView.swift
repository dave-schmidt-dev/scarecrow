import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

public struct ScarecrowMacContentView: View {
    static let availableDestinations = ScarecrowDesign.Destination.allCases.filter { $0 != .inputs && $0 != .connections }
    /// Exposed for contract tests so both native shells keep one Settings order.
    public static let settingsCards = ScarecrowDesign.settingsCards
    public static let settingsContentMaxWidth: CGFloat = 660
    public static let artifactViewerFooterIdentifier =
        "scarecrow.artifact-viewer.footer"
    public static let artifactViewerDismissIdentifier =
        "scarecrow.artifact-viewer.footer.done"
    public static let systemAudioPermissionGuidance =
        "macOS requests System Audio Recording when the first tap-backed recording starts."
    /// Preference callbacks briefly report the transcript sentinel before a
    /// programmatic scroll has settled. Those frames are not evidence that
    /// the owner manually scrolled away from the live edge.
    public static func shouldApplyTranscriptFollowSentinel(
        viewportHeight: CGFloat,
        programmaticScrollUntil: Date?,
        now: Date = Date()
    ) -> Bool {
        guard viewportHeight > 0 else { return false }
        return programmaticScrollUntil.map { $0 <= now } ?? true
    }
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
    @Environment(\.scenePhase) private var scenePhase
    @Environment(\.accessibilityReduceMotion) var reduceMotion
    @State var confirmsDiscard = false
    @State var pendingPairingRemoval: ScarecrowPairingRemoval?
    @State var isEditingSummary = false
    @State var selection: ScarecrowDesign.Destination? = .capture
    @State var renameTarget: ScarecrowMacRecordingRow?
    @State var detailsTarget: ScarecrowMacRecordingRow?
    @State var editDraft = ""
    @State var sharedAudio: ScarecrowMacSharePayload?
    @State var annotationPane = ScarecrowMacAnnotationPaneState()
    @State var selectedAnnotationID: UUID?
    @State var annotationDraft = ""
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
    @State var liveTranscriptProgrammaticScrollUntil: Date?
    /// The window's actual content width. The root `GeometryReader` receives
    /// the hosting window's proposal before the sidebar, pane, or editor can
    /// contribute an intrinsic width. Start from the minimum supported width
    /// so the first frame is conservative until the proposal arrives.
    @State var captureContentWidth: CGFloat = 720
    @AppStorage(ScarecrowMacTextSize.userDefaultsKey)
    var textSizeRawValue = ScarecrowMacTextSize.defaultChoice.rawValue
    /// Collapsed by default and remembered across launches. Reclaiming the
    /// sidebar's width is what the capture screen was given when the split view
    /// came out; the toggle makes that a choice again rather than a removal.
    @AppStorage("ScarecrowMacSidebarExpanded")
    var sidebarExpanded = false
    /// Remembered across launches like the expanded flag. Dragging the divider
    /// writes this; below the label threshold it resolves to the icon rail.
    @AppStorage("ScarecrowMacSidebarWidth")
    var storedSidebarWidth: Double = 208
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
        if let dragging = sidebarDragWidth {
            return min(max(dragging, Self.sidebarRailWidth), Self.sidebarMaxWidth)
        }
        return Self.resolvedSidebarWidth(stored: CGFloat(storedSidebarWidth))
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
        showsSidebar && showsSidebarLabels
            ? resolvedSidebarWidth
            : ScarecrowMacContentView.trafficLightInset + 30
    }

    var showsSidebar: Bool {
        Self.showsSidebar(expanded: sidebarExpanded)
    }

    /// The capture controls use the width left after the optional sidebar.
    var captureLayout: CaptureLayout {
        Self.captureLayout(
            windowWidth: captureContentWidth,
            sidebarWidth: showsSidebar ? resolvedSidebarWidth + 1 : 0)
    }

    public init(model: ScarecrowLocalRecorderViewModel, recordingsDirectory: URL? = nil) {
        self.init(model: model, recordingsDirectory: recordingsDirectory,
                  componentClient: ScarecrowBridgeComponentObservationClient(bridge: model.bridge),
                  selectionClient: ScarecrowBridgeGGUFSelectionClient(bridge: model.bridge),
                  summaryTemplateClient: ScarecrowBridgeSummaryTemplateClient(bridge: model.bridge),
                  connectionClient: ScarecrowBridgeModelConnectionClient(bridge: model.bridge))
    }

    /// The standalone observation client is independent of capture and device routing.
    init(model: ScarecrowLocalRecorderViewModel, recordingsDirectory: URL? = nil,
         componentClient: any ScarecrowComponentServing,
         configuredComponents: [ScarecrowComponentRole: ScarecrowComponentIdentity] = [:],
         selectionClient: (any ScarecrowGGUFSelectionServing)? = nil,
         summaryTemplateClient: (any ScarecrowSummaryTemplateServing)? = nil,
         connectionClient: (any ScarecrowModelConnectionServing)? = nil,
         componentDraftStorage: UserDefaults? = .standard,
         nearbyModel: ScarecrowMacNearbyViewModel? = nil,
         initialDestination: ScarecrowDesign.Destination = .capture) {
        self.model = model
        _selection = State(initialValue: initialDestination)
        _componentsModel = StateObject(wrappedValue: ScarecrowModelsViewModel(
            client: componentClient, configured: configuredComponents, selectionClient: selectionClient,
            summaryTemplateClient: summaryTemplateClient, connectionClient: connectionClient,
            selectionDeadline: 30, draftStorage: componentDraftStorage))
        let directory = (recordingsDirectory ?? ScarecrowMacLibraryLocation.resolve()).standardizedFileURL
        _recordingsDirectory = State(initialValue: directory)
        _shareExporter = State(initialValue: ScarecrowMacShareExporter(recordingsDirectory: directory))
        let recordingsModel = ScarecrowMacRecordingsViewModel(recordingsDirectory: directory)
        _recordings = StateObject(wrappedValue: recordingsModel)
        _nearby = StateObject(wrappedValue: nearbyModel ?? ScarecrowMacNearbyViewModel(
            recordingsDirectory: directory,
            onRecordingCommitted: { [weak recordingsModel] in recordingsModel?.refresh() }
        ))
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
                    .offset(x: showsSidebar ? 0 : -resolvedSidebarWidth)
                    .frame(
                        width: showsSidebar ? resolvedSidebarWidth + 1 : 0,
                        alignment: .leading)
                    .clipped()
                    .opacity(showsSidebar ? 1 : 0)
                    .allowsHitTesting(showsSidebar)
                    .accessibilityHidden(!showsSidebar)

                    Group {
                        switch selection ?? .capture {
                        case .capture: captureScreen
                        case .recordings: recordingsScreen
                        case .inputs: settingsScreen
                        case .connections: settingsScreen
                        case .settings: settingsScreen
                        }
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                }
                .animation(.easeInOut(duration: 0.22), value: showsSidebar)
            }
            // Keep every destination inside the hosting window's proposal.
            // Without this boundary, a fixed annotation pane or editor can
            // expand the root's fitting width and make `captureLayout` select
            // its wide branch against a width the user cannot actually see.
            .frame(
                width: proposedWidth,
                height: geometry.size.height,
                alignment: .topLeading)
            .clipped()
            .onAppear { captureContentWidth = proposedWidth }
            .onChange(of: geometry.size.width) { _, width in
                captureContentWidth = Self.captureContentWidth(windowProposal: width)
            }
        }
        .background(Color.scarecrowBackground.ignoresSafeArea())
        .ignoresSafeArea(.container, edges: .top)
        .preferredColorScheme(.dark)
        .dynamicTypeSize(textSize.dynamicTypeSize)
        .frame(minWidth: 720, minHeight: 620)
        .task { await model.connect() }
        .onChange(of: scenePhase, initial: true) { _, phase in
            nearby.setForegroundEligible(phase == .active)
            if phase == .active { model.refreshMicrophonePermission() }
        }
        .onChange(of: model.runtimeState) { previous, state in
            let startsFreshSession = state == .recording
                && previous != .recording
                && previous != .paused
            if startsFreshSession
                || state == .processing
                || [.idle, .stopped, .discarded].contains(state)
            {
                resetAnnotationPaneForSessionBoundary()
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
        .alert("Rename Recording", isPresented: Binding(
            get: { renameTarget != nil },
            set: { if !$0 { renameTarget = nil } }
        )) {
            TextField("Recording title", text: $editDraft)
            Button("Cancel", role: .cancel) { renameTarget = nil }
            Button("Save") {
                if let row = renameTarget {
                    recordings.updateMetadata(
                        sessionID: row.id,
                        displayTitle: editDraft,
                        details: row.details)
                }
                renameTarget = nil
            }
        }
        .alert("Edit Details", isPresented: Binding(
            get: { detailsTarget != nil },
            set: { if !$0 { detailsTarget = nil } }
        )) {
            TextField("Recording details", text: $editDraft)
            Button("Cancel", role: .cancel) { detailsTarget = nil }
            Button("Save") {
                if let row = detailsTarget {
                    recordings.updateMetadata(
                        sessionID: row.id,
                        displayTitle: row.displayTitle,
                        details: editDraft)
                }
                detailsTarget = nil
            }
        }
        .sheet(item: $sharedAudio) { payload in
            VStack(spacing: ScarecrowDesign.Spacing.l) {
                Text("Share Audio").font(.headline)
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

}
