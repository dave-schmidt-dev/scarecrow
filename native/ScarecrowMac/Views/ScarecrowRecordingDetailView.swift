import AppKit
import SwiftUI
import ScarecrowShared

enum ScarecrowRecordingDetailLayout {
    static let sideBySideWidth: CGFloat = 900
    static func isSideBySide(width: CGFloat) -> Bool { width >= sideBySideWidth }
}

struct ScarecrowRecordingDetailView: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    @ObservedObject var audioPlayback: ScarecrowRecordingPlayback
    let audioLibraryRoot: URL?
    let back: () -> Void
    let runtimeState: ScarecrowBridgeRuntimeState
    let recover: (ScarecrowMacRecordingRow) -> Void
    /// Returns a review model for a speaker label, or nil when voice review is not offered.
    var voiceReview: ((String) -> ScarecrowVoiceReviewViewModel?)?
    var readingAnchor: Binding<String?>?
    var participantBridge: (any ScarecrowBridgeServing)?
    /// Where interrupted recordings are read and played from; nil hides that evidence.
    var recoveryEvidence: (root: URL, player: ScarecrowRecoveryAudioPlayer)?
    /// Asks the library to confirm moving a recording to Trash.
    var moveToTrash: ((ScarecrowMacRecordingRow) -> Void)?
    var priorContextCapabilities: Set<String> = []
    @State private var richSummaryAnchor: String?
    @State private var richTranscriptAnchor: String?
    @State private var participantRows = ScarecrowParticipantRows()
    @State private var participantError: String?
    @State private var savingParticipants = false
    @State private var editingParticipants = false
    @State private var editing = false
    @State private var showsHistory = false
    @State private var showsExport = false
    @State private var showsReport = false
    @State private var pendingLegacyReprocess: ScarecrowMacRecordingRow?
    @State private var selectedAudioChannel = "mic"


    init(detail: ScarecrowRecordingDetailViewModel, back: @escaping () -> Void,
         recover: @escaping (ScarecrowMacRecordingRow) -> Void, editing: Bool = false, runtimeState: ScarecrowBridgeRuntimeState = .idle,
         readingAnchor: Binding<String?>? = nil, participantBridge: (any ScarecrowBridgeServing)? = nil,
         priorContextCapabilities: Set<String> = [],
         recoveryEvidence: (root: URL, player: ScarecrowRecoveryAudioPlayer)? = nil,
         moveToTrash: ((ScarecrowMacRecordingRow) -> Void)? = nil,
         voiceReview: ((String) -> ScarecrowVoiceReviewViewModel?)? = nil,
         audioPlayback: ScarecrowRecordingPlayback = .init(), audioLibraryRoot: URL? = nil) {
        _audioPlayback = ObservedObject(wrappedValue: audioPlayback)
        self.audioLibraryRoot = audioLibraryRoot
        self.recoveryEvidence = recoveryEvidence
        self.moveToTrash = moveToTrash
        self.readingAnchor = readingAnchor
        self.participantBridge = participantBridge
        self.priorContextCapabilities = priorContextCapabilities
        self.voiceReview = voiceReview
        self.detail = detail; self.back = back; self.recover = recover; self.runtimeState = runtimeState
        _editing = State(initialValue: editing)
    }

    var body: some View {
        ScrollViewReader { proxy in
            content
                .frame(maxWidth: .infinity, alignment: .leading)
                .onGeometryChange(for: Bool.self) { geometry in
                    ScarecrowRecordingDetailLayout.isSideBySide(width: geometry.size.width)
                } action: { wide in
                    if detail.isSideBySide != wide { detail.isSideBySide = wide }
                }
                .onChange(of: detail.richRequest, initial: true) { _, _ in detail.refreshRichTranscript() }
                .onChange(of: detail.richTranscript.jumpGeneration) { _, _ in
                    guard let target = detail.richTranscript.target else { return }
                    Task { @MainActor in
                        await Task.yield()
                        guard detail.richTranscript.target == target else { return }
                        let id = target.hasPrefix("rich.transcript.") ? String(target.dropFirst("rich.transcript.".count)) : target
                        if target.hasPrefix("rich.transcript.") { readingAnchor?.wrappedValue = id; richTranscriptAnchor = id }
                        else if target.hasPrefix("rich.task.") { richTranscriptAnchor = id; readingAnchor?.wrappedValue = id }
                        else { richSummaryAnchor = id }
                        proxy.scrollTo(id, anchor: .center)
                    }
                }
                .onDisappear { detail.richTranscript.invalidate() }
        }
    }

    /// Sections that load on their own and take no space while they have nothing to show.
    private func contextSections(_ row: ScarecrowMacRecordingRow, bridge: ScarecrowBridgeClient) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            if priorContextCapabilities.contains(ScarecrowBridgePriorContextService.capability) {
                ScarecrowRecordingLinksContainer(
                    address: row.canonicalDirectoryName, bridge: bridge, isSupported: true)
            }
            if row.processingState == .complete {
                ScarecrowSavedAgendaSection(address: row.canonicalDirectoryName, bridge: bridge) { id in
                    if !detail.isSideBySide { detail.selectedTab = "Transcript" }
                    // A line split between speakers is shown under its parent's id.
                    let line = ScarecrowSpeakerTurn.splitParentID(of: id) ?? id
                    richTranscriptAnchor = line
                    readingAnchor?.wrappedValue = line
                }
            }
            if row.processingState == .complete, let audioLibraryRoot {
                ScarecrowRecordingAttachmentsContainer(
                    address: row.canonicalDirectoryName, bridge: bridge, libraryRoot: audioLibraryRoot)
            }
        }
    }

    private var content: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            ViewThatFits(in: .horizontal) {
                HStack { navigation; Spacer(); actions }
                VStack(alignment: .leading) { navigation; actions }
            }
            if showsHistory, let document = detail.document {
                ScarecrowRecordingChangeHistory(document: document)
            }
            if let status = detail.copyStatusMessage {
                Text(status).scarecrowFont(.caption)
                    .foregroundStyle(status.contains("could not") ? Color.scarecrowError : Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.recording.copyTranscript.status")
            }
            if let row = detail.row {
                Text(row.displayTitle ?? row.recordedAt.formatted(date: .abbreviated, time: .shortened)).scarecrowFont(.title2)
                Text(row.canonicalDirectoryName).scarecrowFont(.caption.monospaced()).foregroundStyle(Color.scarecrowTextMuted)
                Text(row.processingState.libraryLabel).foregroundStyle(Color.scarecrowTextSecondary)
                if let details = row.details { Text(details).foregroundStyle(Color.scarecrowTextSecondary) }
                if let phase = row.processingPhase { Text("Phase: \(phase)").scarecrowFont(.caption) }
                if row.processingState == .complete,
                   Self.offersAudioControls(for: row.audioInventory),
                   let audioLibraryRoot {
                    ScarecrowRecordingDetailAudioControls(
                        row: row, playback: audioPlayback, libraryRoot: audioLibraryRoot,
                        selection: $selectedAudioChannel)
                }
                if let bridge = participantBridge as? ScarecrowBridgeClient {
                    contextSections(row, bridge: bridge).id(row.canonicalDirectoryName)
                }
                if row.processingState != .complete {
                    Text(Self.recoveryContext(for: row))
                    if row.needsRecovery, let recoveryEvidence {
                        ScarecrowRecoveryEvidenceView(
                            row: row, root: recoveryEvidence.root, player: recoveryEvidence.player,
                            showsTranscriptLines: true)
                    }
                    if row.recoveryDisposition.isNoRecoverableAudio || row.isInterruptedUnrecoveredCapture
                        || row.isTrashableInterruptedPhoneImport, let moveToTrash {
                        Button("Move to Trash…") { moveToTrash(row) }
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                            .help("You can restore the recording from Finder.")
                            .accessibilityIdentifier("scarecrow.recording.recovery.trash")
                    }
                    if row.enabledActions.contains(.recover) {
                        Button(Self.recoveryLabel(for: row)) {
                            if case .legacyReprocess = row.recoveryDisposition {
                                pendingLegacyReprocess = row
                            } else if case .nativeResume = row.recoveryDisposition {
                                recover(row)
                            } else if case .audioImportResume = row.recoveryDisposition {
                                recover(row)
                            } else if case .phoneImportResume = row.recoveryDisposition {
                                recover(row)
                            }
                        }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                        .disabled(recoveryIsBusy)
                        .accessibilityIdentifier("scarecrow.recording.recovery")
                    }
                }
            }
            if detail.isLoading { ProgressView("Loading recording…") }
            if detail.isSaving { ProgressView("Saving durable changes…") }
            if let error = detail.errorMessage { recordingDetailNotice(error) }
            if let document = detail.document {
                if !document.correctionStateAvailable {
                    recordingDetailNotice("Available original text only · correction state unavailable. Original source is unavailable where provenance is absent. Editing and corrected export are disabled.")
                }
                if document.isReadOnly { recordingDetailNotice("The document service is unavailable or this recording is read-only. Editing is disabled.") }
                if let reason = Self.protectionReason(document) { recordingDetailNotice(reason) }
                if let retained = detail.retainedCorrections {
                    DisclosureGroup("Retained corrections") { Text(retained).scarecrowFont(.caption.monospaced()).textSelection(.enabled) }
                }
                if !detail.isSideBySide {
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        ForEach(["Transcript", "Summary"], id: \.self) { option in
                            Button(option) { detail.selectedTab = option }
                                .buttonStyle(ScarecrowMacActionButtonStyle(
                                    emphasis: detail.selectedTab == option ? .prominent : .standard))
                                .accessibilityAddTraits(detail.selectedTab == option ? [.isSelected] : [])
                                .accessibilityIdentifier("scarecrow.recording.tab.\(option.lowercased())")
                        }
                    }
                    .accessibilityElement(children: .contain)
                    .accessibilityLabel("Recording view")
                }
                if let inputDigest = document.inputDigest, let row = detail.row {
                    let origin = detail.summaryVersions.first(where: { $0.selected })?.origin
                    ScarecrowSummaryRegenerationStatus(coordinator: detail.summaryRegeneration,
                        namespace: detail.namespace, address: row.canonicalDirectoryName,
                        revision: document.revision, inputDigest: inputDigest,
                        offersRegenerate: ["human", "export", "unknown"].contains(origin ?? "")
                            || detail.summaryVersionList?.legacyProvenanceUnknown == true
                            || (document.selectedSummaryVersionID == nil && !(document.summaryText ?? "").isEmpty),
                        regenerate: { detail.regenerateSummaryExplicitly() },
                        cancel: { detail.cancelSummaryRegeneration() })
                }
                ScarecrowReferencesSection(model: detail.references) { item in
                    if !detail.isSideBySide { detail.selectedTab = "Transcript" }
                    richTranscriptAnchor = item.sourceID
                    readingAnchor?.wrappedValue = item.sourceID
                }
                if let snapshot = detail.richTranscript.snapshot, snapshot.envelope.status == "uncited" {
                    Text("No verified source links are available for this summary.").scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
                if detail.richTranscript.isLoading { ProgressView("Verifying source links…") }
                if let error = detail.richTranscript.errorMessage {
                    HStack {
                        Text(error).scarecrowFont(.caption)
                        Button("Retry source links") { detail.richTranscript.invalidate(); detail.refreshRichTranscript() }
                    }
                }
                if detail.isSideBySide {
                    HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.m) {
                        ScrollView {
                            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                                ScarecrowRecordingTranscriptSection(
                                    detail: detail, audioPlayback: audioPlayback,
                                    libraryRoot: audioLibraryRoot, selectedAudioChannel: selectedAudioChannel,
                                    selectAudioChannel: { selectedAudioChannel = $0 },
                                    highlightsLinkedRows: true)
                                    .scrollTargetLayout()
                                transcriptExtras(document)
                            }
                        }
                        .frame(maxWidth: .infinity, minHeight: 240, maxHeight: 600)
                        .scrollPosition(id: readingAnchor ?? $richTranscriptAnchor, anchor: .top)
                        .accessibilityIdentifier("scarecrow.recording.pane.transcript")
                        summaryPane(document)
                            .frame(maxWidth: .infinity)
                            .accessibilityIdentifier("scarecrow.recording.pane.summary")
                    }
                } else if detail.selectedTab == "Summary" {
                    summaryPane(document)
                } else {
                    ScrollView {
                        ScarecrowRecordingTranscriptSection(
                            detail: detail, audioPlayback: audioPlayback,
                            libraryRoot: audioLibraryRoot, selectedAudioChannel: selectedAudioChannel,
                            selectAudioChannel: { selectedAudioChannel = $0 })
                            .scrollTargetLayout()
                    }.frame(minHeight: 240, maxHeight: 600)
                     .scrollPosition(id: readingAnchor ?? $richTranscriptAnchor, anchor: .top)
                    transcriptExtras(document)
                }
            } else if !detail.isLoading {
                Text("Verified recording text is unavailable.").foregroundStyle(Color.scarecrowTextSecondary)
                if let summary = detail.sourceSummary {
                    Text("Original-source snapshot · correction state unavailable").scarecrowFont(.caption)
                    ScarecrowSummaryMarkdownView(markdown: summary)
                } else { Text("No summary is available.").scarecrowFont(.caption) }
            }
            ScarecrowRecordingInlineStatus(detail: detail)
            ScarecrowRetainedSpeakerSplitDraftNotice(detail: detail)
            if detail.hasDraft && (!editing || !detail.canEdit) && detail.draft.speakerSplits.isEmpty {
                DisclosureGroup("Retained draft") {
                    ForEach(detail.draft.texts.keys.sorted(), id: \.self) { key in
                        Text(detail.draft.texts[key] ?? "").textSelection(.enabled)
                    }
                    Text(detail.draft.note).textSelection(.enabled)
                }
            }
        }
        .textSelection(.enabled)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.recording.detail")
        .sealsInlineEditOnResign(detail)
        .sheet(isPresented: $showsExport) {
            if let model = detail.exportModel, let row = detail.row, let document = detail.document {
                ScarecrowRecordingExportSheet(model: model, row: row, document: document)
            }
        }
        .sheet(isPresented: $showsReport) {
            if let model = detail.reportModel, let row = detail.row, let document = detail.document {
                ScarecrowRecordingReportSheet(model: model, row: row, document: document)
            }
        }
        .sheet(isPresented: $detail.isBulkSpeakerActive) {
            ScarecrowRecordingBulkSpeakerSheet(detail: detail)
        }
        .confirmationDialog(
            "Reprocess this legacy recording?",
            isPresented: Binding(
                get: { pendingLegacyReprocess != nil },
                set: { if !$0 { pendingLegacyReprocess = nil } }),
            titleVisibility: .visible,
            presenting: pendingLegacyReprocess
        ) { row in
            Button("Reprocess as a new run") {
                pendingLegacyReprocess = nil
                recover(row)
            }
            .accessibilityIdentifier("scarecrow.recording.recovery.confirm")
            Button("Cancel", role: .cancel) { pendingLegacyReprocess = nil }
                .accessibilityIdentifier("scarecrow.recording.recovery.cancel")
        } message: { row in
            Text(Self.recoveryConfirmation(for: row))
        }
    }

    private func summaryPane(_ document: ScarecrowRecordingDocument) -> some View {
        ScrollView {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                if let provenance = detail.selectedSummaryProvenance {
                    Text(provenance)
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                }
                if let summary = document.summaryText, !summary.isEmpty {
                    ScarecrowRecordingSummarySectionsView(detail: detail, summary: summary)
                } else { Text("No summary is available. The transcript remains available.") }
                ScarecrowSummaryVersionsBrowser(detail: detail)
            }.scrollTargetLayout()
        }
        .frame(minHeight: 240, maxHeight: 600)
        .scrollPosition(id: $richSummaryAnchor, anchor: .center)
    }

    @ViewBuilder private func transcriptExtras(_ document: ScarecrowRecordingDocument) -> some View {
        archivedParticipants
        if let voiceReview {
            ForEach(speakerLabels(document), id: \.self) { label in
                if let model = voiceReview(label) {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                        Text(label).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                        ScarecrowVoiceReviewView(model: model)
                    }
                }
            }
        }
    }

    private var recoveryIsBusy: Bool {
        [.recording, .paused, .processing].contains(runtimeState)
    }

    private static func recoveryContext(for row: ScarecrowMacRecordingRow) -> String {
        if case .legacyReprocess = row.recoveryDisposition {
            return "Review the original recording before choosing whether to start processing again."
        }
        switch row.recoveryDisposition {
        case .legacyUnavailable(let reason), .unavailable(let reason), .noRecoverableAudio(let reason): return reason
        case .audioImportUnavailable(let reason), .phoneImportUnavailable(let reason): return reason
        case .audioImportResume: return "Resume continues imported audio processing from its saved checkpoint."
        case .phoneImportResume: return "Resume continues iPhone import processing from its saved checkpoint."
        case .none, .nativeResume, .legacyReprocess: break
        }
        return "This recording is read-only while active, processing, or awaiting recovery."
    }

    private static func recoveryConfirmation(for row: ScarecrowMacRecordingRow) -> String {
        if row.processingState == .awaitingDecision {
            return "The earlier run was waiting for a decision. This starts processing again as a new run with a new decision flow; it does not resume that old decision."
        }
        return "This starts processing again from the original recording as a new run. The original files stay in place."
    }

    private func speakerLabels(_ document: ScarecrowRecordingDocument) -> [String] {
        var seen = Set<String>()
        return document.entries.compactMap(\.speaker).filter { !$0.isEmpty && seen.insert($0).inserted }
    }

    private var navigation: some View {
        Button("Back to Recordings", systemImage: "chevron.left", action: back)
            .buttonStyle(ScarecrowMacActionButtonStyle())
    }

    private var actions: some View {
        ViewThatFits(in: .horizontal) {
            HStack { reloadAction; historyAction; bulkAssignAction; copyTranscriptAction; copySummaryAction; exportAction; reportAction; undoAction }
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                HStack { reloadAction; historyAction; bulkAssignAction; copyTranscriptAction; copySummaryAction }
                HStack { exportAction; reportAction; undoAction }
            }
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                HStack { reloadAction; historyAction }
                HStack { bulkAssignAction; copyTranscriptAction }
                HStack { copySummaryAction; exportAction }
                HStack { reportAction; undoAction }
            }
        }
        .buttonStyle(ScarecrowMacActionButtonStyle())
    }

    @ViewBuilder private var bulkAssignAction: some View {
        if detail.canBulkAssignSpeakers {
            Button("Assign speaker…") {
                Task { await detail.openBulkSpeakerAssignment() }
            }
            .disabled(detail.isLoading || detail.isSaving)
            .accessibilityIdentifier("scarecrow.recording.bulkSpeakerAssignment")
        }
    }

    private var reloadAction: some View {
        Button("Reload") { if let row = detail.row { Task { await detail.select(row) } } }
            .disabled(detail.isLoading || detail.isSaving)
    }

    private var historyAction: some View {
        Button(showsHistory ? "Hide history" : "Change history") { showsHistory.toggle() }
            .disabled(detail.document == nil)
            .accessibilityIdentifier("scarecrow.recording.history.open")
    }

    @ViewBuilder private var copyTranscriptAction: some View {
        if let row = detail.row {
            Button("Copy Transcript", systemImage: "doc.on.doc") {
                detail.copyTranscript(recordingID: row.canonicalDirectoryName)
            }
            .disabled(!detail.canCopyTranscript)
            .accessibilityIdentifier("scarecrow.recording.copyTranscript")
        }
    }

    @ViewBuilder private var copySummaryAction: some View {
        if let row = detail.row {
            Button("Copy Summary", systemImage: "doc.on.doc") {
                detail.copySummary(recordingID: row.canonicalDirectoryName)
            }
            .disabled(!detail.canCopySummary)
            .accessibilityIdentifier("scarecrow.recording.copySummary")
        }
    }

    private var exportAction: some View {
        Button("Export…") { showsExport = true }.disabled(!detail.canExport || detail.exportModel == nil)
    }

    private var reportAction: some View {
        Button("Create Report…") { showsReport = true }.disabled(!detail.canExport || detail.reportModel == nil)
    }

    private var undoAction: some View {
        ScarecrowRecordingInlineUndoControl(detail: detail)
    }
    @ViewBuilder
    private var archivedParticipants: some View {
        if let bridge = participantBridge {
            if editingParticipants {
                ScarecrowParticipantRowsEditor(rows: $participantRows, enabled: !savingParticipants,
                                               organizationEnabled: true, metadataOnly: true)
                if let participantError { recordingDetailNotice(participantError) }
                HStack {
                    Button(savingParticipants ? "Saving…" : "Save organization") {
                        guard !savingParticipants else { return }; savingParticipants = true; participantError = nil
                        let draft = participantRows
                        Task {
                            do { try await detail.saveArchiveParticipants(draft, bridge: bridge); editingParticipants = false }
                            catch { participantError = "Organization could not be saved. Your draft is kept. \(error.localizedDescription)" }
                            savingParticipants = false
                        }
                    }.disabled(savingParticipants || !detail.canEdit || detail.hasDraft)
                    Button("Cancel") { editingParticipants = false }.disabled(savingParticipants)
                }.buttonStyle(ScarecrowMacActionButtonStyle())
            } else {
                Button("Participant organization", systemImage: "person.2") {
                    guard !savingParticipants else { return }; savingParticipants = true
                    Task {
                        do { participantRows = try await detail.participantRowsForArchive(bridge: bridge); participantError = nil; editingParticipants = true }
                        catch { participantError = error.localizedDescription }
                        savingParticipants = false
                    }
                }.buttonStyle(ScarecrowMacActionButtonStyle()).disabled(!detail.canEdit || detail.hasDraft || savingParticipants)
                if let participantError { recordingDetailNotice(participantError) }
            }
        }
    }
    /// Used by the banner even when protection is read-only without a conflict.
    static func protectionReason(_ document: ScarecrowRecordingDocument) -> String? {
        guard document.hasConflict || document.isReadOnly || !document.correctionStateAvailable else { return nil }
        return document.conflictReason ?? (document.hasConflict
            ? "The original transcript changed. Corrections are retained for review; corrected export is unavailable."
            : nil)
    }
    static func recoveryLabel(_ state: ScarecrowMacRecordingRow.ProcessingState) -> String {
        switch state {
        case .awaitingDecision: "Resume Decision"
        case .interrupted: "Reprocess"
        default: "Review Recovery"
        }
    }

    static func recoveryLabel(for row: ScarecrowMacRecordingRow) -> String {
        if case .legacyReprocess = row.recoveryDisposition { return "Reprocess…" }
        return recoveryLabel(row.processingState)
    }

    static func offersAudioControls(for inventory: ScarecrowMacRecordingAudioInventory) -> Bool {
        // Top-level inventory notices can be unrelated to audio recovery.
        inventory.channels.contains(where: { $0.unavailableReason == nil && !$0.segments.isEmpty })
            || inventory.channels.contains(where: { $0.unavailableReason != nil })
            || inventory.blockedReason != nil
    }
}

extension ScarecrowMacRecordingRow.ProcessingState {
    var libraryLabel: String {
        switch self {
        case .complete: "Ready"
        case .active: "Active"
        case .processing: "Processing"
        case .interrupted: "Processing interrupted"
        case .interruptedRecording: "Interrupted during recording — review recovery"
        case .interruptedRecordingManual: "Interrupted during recording — manual recovery required"
        case .awaitingDecision: "Awaiting a decision"
        }
    }
}

@MainActor
func recordingDetailNotice(_ text: String) -> some View {
    Text(text).scarecrowFont(.callout).foregroundStyle(Color.scarecrowError).textSelection(.enabled)
}

struct ScarecrowRecordingAudioRetryFence: Equatable {
    private(set) var recordingID: String?
    private(set) var generation = 0
    private(set) var isRechecking = false

    init() {}

    mutating func select(_ recordingID: String) {
        guard self.recordingID != recordingID else { return }
        self.recordingID = recordingID
        generation += 1
        isRechecking = false
    }

    mutating func begin(for recordingID: String) -> Int {
        select(recordingID)
        generation += 1
        isRechecking = true
        return generation
    }

    mutating func invalidate() {
        generation += 1
        isRechecking = false
    }

    func accepts(_ generation: Int, for recordingID: String) -> Bool {
        self.recordingID == recordingID && self.generation == generation
    }

    mutating func finish(_ generation: Int, for recordingID: String) -> Bool {
        guard accepts(generation, for: recordingID) else { return false }
        isRechecking = false
        return true
    }
}

private struct ScarecrowRecordingDetailAudioControls: View {
    let row: ScarecrowMacRecordingRow
    @ObservedObject var playback: ScarecrowRecordingPlayback
    let libraryRoot: URL
    @Binding var selection: String
    @State private var scrubPosition = 0.0
    @State private var isScrubbing = false
    @State private var rescannedInventory: ScarecrowMacRecordingAudioInventory?
    @State private var retryFence = ScarecrowRecordingAudioRetryFence()

    private var inventory: ScarecrowMacRecordingAudioInventory { rescannedInventory ?? row.audioInventory }

    private var channels: [ScarecrowRecordingAudioChannel] {
        inventory.channels.filter { $0.unavailableReason == nil && !$0.segments.isEmpty }
    }

    private var options: [String] {
        channels.map(\.name) + (inventory.mixed?.mix == nil ? [] : [ScarecrowRecordingMixedAlignment.channelName])
    }

    private var ownsCurrentPlayback: Bool {
        playback.recordingID == row.canonicalDirectoryName
            && (playback.channelName == selection || playback.isBoundedQuotePlayback)
    }
    private var isCurrentPlaybackPlaying: Bool { ownsCurrentPlayback && playback.isPlaying }
    private var canSkip: Bool { ownsCurrentPlayback && playback.canSeek && !playback.isPreparing }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Picker("Audio source", selection: $selection) {
                    ForEach(options, id: \.self) { name in
                        Text(ScarecrowRecordingAudioChannel.displayName(for: name)).tag(name)
                    }
                }
                .pickerStyle(.menu)
                .accessibilityIdentifier("scarecrow.recording.audio.source")
                if playback.recordingID == row.canonicalDirectoryName,
                   playback.isPlaying, !ownsCurrentPlayback,
                   let active = playback.channelName {
                    Text("Playing \(ScarecrowRecordingAudioChannel.displayName(for: active))")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                }
                Button {
                    if playback.recordingID == row.canonicalDirectoryName,
                       ownsCurrentPlayback {
                        playback.isPlaying ? playback.pause() : playback.resume()
                    } else {
                        start(selection)
                    }
                } label: {
                    Image(systemName: isCurrentPlaybackPlaying ? "pause.fill" : "play.fill")
                }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                .disabled(playback.isPreparing || options.isEmpty)
                .help(isCurrentPlaybackPlaying ? "Pause audio" : "Play audio")
                .accessibilityLabel(isCurrentPlaybackPlaying ? "Pause audio" : "Play audio")
                .accessibilityIdentifier("scarecrow.recording.audio.playPause")
                Button { playback.seek(to: max(0, playback.position - 15)) } label: {
                    Image(systemName: "gobackward.15")
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(!canSkip)
                .help("Go back 15 seconds")
                .accessibilityIdentifier("scarecrow.recording.audio.back15")
                Button { playback.seek(to: min(playback.duration ?? 0, playback.position + 15)) } label: {
                    Image(systemName: "goforward.15")
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(!canSkip)
                .help("Go forward 15 seconds")
                .accessibilityIdentifier("scarecrow.recording.audio.forward15")
                Text(positionLabel).scarecrowFont(.caption.monospaced()).foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.recording.audio.position")
                Button { playback.stop() } label: { Image(systemName: "stop.fill") }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(playback.recordingID != row.canonicalDirectoryName)
                    .help("Stop audio")
                    .accessibilityIdentifier("scarecrow.recording.audio.stop")
            }
            if options.isEmpty {
                Text(inventory.blockedReason ?? inventory.unavailableReason
                     ?? inventory.channels.compactMap(\.unavailableReason).first
                     ?? "No verified audio source is available.")
                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowError)
                    .accessibilityIdentifier("scarecrow.recording.audio.unavailable")
                Button(retryFence.isRechecking ? "Checking audio…" : "Retry audio check") {
                    retryAudioCheck()
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(retryFence.isRechecking)
                .accessibilityIdentifier("scarecrow.recording.audio.recheck")
            }
            if let duration = playback.duration, duration > 0,
               playback.recordingID == row.canonicalDirectoryName, playback.canSeek {
                Slider(value: $scrubPosition, in: 0...duration, onEditingChanged: { editing in
                    isScrubbing = editing
                    if editing { scrubPosition = playback.position }
                    else { playback.seek(to: scrubPosition) }
                })
                .accessibilityLabel("Playback position")
                .disabled(playback.isPreparing)
                .accessibilityIdentifier("scarecrow.recording.audio.seek")
            } else if playback.recordingID == row.canonicalDirectoryName,
                      playback.isBoundedQuotePlayback {
                Text("Verified quote playback · seeking is disabled.")
                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
            }
            if playback.isPreparing, playback.recordingID == row.canonicalDirectoryName {
                ProgressView("Verifying audio…").controlSize(.small)
            }
            if let error = playback.error, playback.recordingID == row.canonicalDirectoryName {
                Text(error).scarecrowFont(.caption).foregroundStyle(Color.scarecrowError)
                    .accessibilityIdentifier("scarecrow.recording.audio.error")
            }
        }
        .padding(ScarecrowDesign.Spacing.s)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: CGFloat(ScarecrowDesign.Metrics.cardCornerRadius)))
        .onAppear {
            retryFence.select(row.canonicalDirectoryName)
            if playback.recordingID == row.canonicalDirectoryName,
               let active = playback.channelName, options.contains(active) {
                selection = active
            } else if !options.contains(selection) {
                selection = defaultChannel
            }
        }
        .onChange(of: row.canonicalDirectoryName) { _, recordingID in
            retryFence.select(recordingID)
            rescannedInventory = nil
            selection = defaultChannel
        }
        .onDisappear {
            retryFence.invalidate()
        }
        .onChange(of: row.audioInventory) { _, latest in rescannedInventory = latest }
        .onChange(of: playback.position) { _, position in
            if !isScrubbing, playback.recordingID == row.canonicalDirectoryName { scrubPosition = position }
        }
        .onChange(of: playback.duration) { _, duration in
            scrubPosition = min(playback.position, duration ?? 0)
        }
    }

    private var defaultChannel: String {
        if options.contains("imported") { return "imported" }
        if options.contains("mic") { return "mic" }
        return options.first ?? "sys"
    }

    private var positionLabel: String {
        let duration = playback.recordingID == row.canonicalDirectoryName ? playback.duration : nil
        let position = playback.recordingID == row.canonicalDirectoryName ? playback.position : 0
        return "\(ScarecrowSpeakerTurnRow.elapsedLabel(position)) / \(duration.map(ScarecrowSpeakerTurnRow.elapsedLabel) ?? "--:--")"
    }

    private func start(_ name: String) {
        if name == ScarecrowRecordingMixedAlignment.channelName,
           let mix = inventory.mixed?.mix {
            playback.playVerifiedMix(mix, recordingID: row.canonicalDirectoryName, libraryRoot: libraryRoot)
        } else if let channel = channels.first(where: { $0.name == name }) {
            playback.playVerifiedChannel(channel, recordingID: row.canonicalDirectoryName,
                                         libraryRoot: libraryRoot)
        } else {
            playback.reportUnavailable("This audio channel is no longer available.",
                                        recordingID: row.canonicalDirectoryName)
        }
    }

    @MainActor
    private func retryAudioCheck() {
        guard !retryFence.isRechecking else { return }
        let root = libraryRoot.standardizedFileURL
        let session = root.appendingPathComponent(row.canonicalDirectoryName, isDirectory: true)
        let recordingID = row.canonicalDirectoryName
        let retryGeneration = retryFence.begin(for: recordingID)
        Task {
            let refreshed = await Task.detached(priority: .utility) {
                ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: root)
            }.value
            guard retryFence.finish(retryGeneration, for: recordingID) else { return }
            rescannedInventory = refreshed
            if !options.contains(selection) { selection = defaultChannel }
        }
    }
}
