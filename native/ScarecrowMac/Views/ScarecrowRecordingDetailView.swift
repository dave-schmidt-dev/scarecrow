import AppKit
import SwiftUI
import ScarecrowShared

struct ScarecrowRecordingDetailView: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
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


    init(detail: ScarecrowRecordingDetailViewModel, back: @escaping () -> Void,
         recover: @escaping (ScarecrowMacRecordingRow) -> Void, editing: Bool = false, runtimeState: ScarecrowBridgeRuntimeState = .idle,
         readingAnchor: Binding<String?>? = nil, participantBridge: (any ScarecrowBridgeServing)? = nil,
         priorContextCapabilities: Set<String> = [],
         recoveryEvidence: (root: URL, player: ScarecrowRecoveryAudioPlayer)? = nil,
         moveToTrash: ((ScarecrowMacRecordingRow) -> Void)? = nil,
         voiceReview: ((String) -> ScarecrowVoiceReviewViewModel?)? = nil) {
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

    private var content: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            ViewThatFits(in: .horizontal) {
                HStack { navigation; Spacer(); actions }
                VStack(alignment: .leading) { navigation; actions }
            }
            if let row = detail.row {
                Text(row.displayTitle ?? row.recordedAt.formatted(date: .abbreviated, time: .shortened)).scarecrowFont(.title2)
                Text(row.canonicalDirectoryName).scarecrowFont(.caption.monospaced()).foregroundStyle(Color.scarecrowTextMuted)
                Text(row.processingState.libraryLabel).foregroundStyle(Color.scarecrowTextSecondary)
                if let details = row.details { Text(details).foregroundStyle(Color.scarecrowTextSecondary) }
                if let phase = row.processingPhase { Text("Phase: \(phase)").scarecrowFont(.caption) }
                if priorContextCapabilities.contains(ScarecrowBridgePriorContextService.capability),
                   let bridge = participantBridge as? ScarecrowBridgeClient {
                    ScarecrowRecordingLinksContainer(
                        address: row.canonicalDirectoryName, bridge: bridge, isSupported: true)
                        .id(row.canonicalDirectoryName)
                }
                if row.processingState != .complete {
                    Text(Self.recoveryContext(for: row))
                    if row.needsRecovery, let recoveryEvidence {
                        ScarecrowRecoveryEvidenceView(
                            row: row, root: recoveryEvidence.root, player: recoveryEvidence.player,
                            showsTranscriptLines: true)
                    }
                    if row.recoveryDisposition.isNoRecoverableAudio || row.isInterruptedUnrecoveredCapture, let moveToTrash {
                        Button("Move to Trash…") { moveToTrash(row) }
                            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
                            .help("The recording can be recovered from Trash.")
                            .accessibilityIdentifier("scarecrow.recording.recovery.trash")
                    }
                    if row.enabledActions.contains(.recover) {
                        Button(Self.recoveryLabel(for: row)) {
                            if case .legacyReprocess = row.recoveryDisposition {
                                pendingLegacyReprocess = row
                            } else if case .nativeResume = row.recoveryDisposition {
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
            if let error = detail.errorMessage { notice(error) }
            if let document = detail.document {
                if !document.correctionStateAvailable {
                    notice("Available original text only · correction state unavailable. Original source is unavailable where provenance is absent. Editing and corrected export are disabled.")
                }
                if document.isReadOnly { notice("The document service is unavailable or this recording is read-only. Editing is disabled.") }
                if let reason = Self.protectionReason(document) { notice(reason) }
                if let retained = detail.retainedCorrections {
                    DisclosureGroup("Retained corrections") { Text(retained).scarecrowFont(.caption.monospaced()).textSelection(.enabled) }
                }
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
                    detail.selectedTab = "Transcript"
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
                if detail.selectedTab == "Summary" {
                    ScrollView {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                    if let provenance = detail.selectedSummaryProvenance {
                        Text(provenance)
                            .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                    }
                    if let summary = document.summaryText, !summary.isEmpty {
                        ScarecrowRecordingSummarySectionsView(detail: detail, summary: summary)
                    } else { Text("No summary is available. The transcript remains available.") }
                    summaryVersionsBrowser
                    }.scrollTargetLayout()
                    }.frame(minHeight: 240, maxHeight: 600)
                     .scrollPosition(id: $richSummaryAnchor, anchor: .center)
                } else {
                    ScrollView {
                        ScarecrowRecordingTranscriptSection(detail: detail).scrollTargetLayout()
                    }.frame(minHeight: 240, maxHeight: 600)
                     .scrollPosition(id: readingAnchor ?? $richTranscriptAnchor, anchor: .top)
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
                if showsHistory {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                        Text("Change history").scarecrowFont(.headline)
                        if !document.historyComplete { Text("History is incomplete and read-only for this reader.") }
                        else if let metadata = document.historyMetadata {
                            ScarecrowRecordingHistoryHorizonView(metadata: metadata)
                        } else if document.history.isEmpty { Text("No saved changes.") }
                        ForEach(document.history, id: \.revision) { entry in
                            Text("Revision \(entry.revision) · \(entry.action) · \(entry.timestamp.formatted())").scarecrowFont(.caption)
                        }
                    }
                }
            } else if !detail.isLoading {
                Text("Verified recording text is unavailable.").foregroundStyle(Color.scarecrowTextSecondary)
                if let summary = detail.sourceSummary {
                    Text("Original-source snapshot · correction state unavailable").scarecrowFont(.caption)
                    ScarecrowSummaryMarkdownView(markdown: summary)
                } else { Text("No summary is available.").scarecrowFont(.caption) }
            }
            ScarecrowRecordingInlineStatus(detail: detail)
            if detail.hasDraft && (!editing || !detail.canEdit) {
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

    private var recoveryIsBusy: Bool {
        [.recording, .paused, .processing].contains(runtimeState)
    }

    private static func recoveryContext(for row: ScarecrowMacRecordingRow) -> String {
        if case .legacyReprocess = row.recoveryDisposition {
            return "Review the original recording before choosing whether to start processing again."
        }
        switch row.recoveryDisposition {
        case .legacyUnavailable(let reason), .unavailable(let reason), .noRecoverableAudio(let reason): return reason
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
    private var summaryVersionsBrowser: some View {
        DisclosureGroup {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                if detail.isLoadingSummaryVersions {
                    ProgressView("Loading retained summaries…")
                }
                if detail.isLoadingSummaryPreview {
                    ProgressView("Verifying preview…")
                }
                if detail.isSelectingSummaryVersion {
                    ProgressView("Selecting summary and reloading recording…")
                }
                if let error = detail.summaryVersionError {
                    notice(error)
                    if detail.needsSummarySelectionReload, let row = detail.row {
                        Button("Reload recording") { Task { await detail.select(row) } }
                            .disabled(detail.isLoading || detail.isSaving)
                        if detail.hasPendingSummarySelection {
                            Text("Discarding abandons the local retry only. Reload to confirm the saved selection.")
                                .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                            Button("Discard pending selection") {
                                detail.discardPendingSummarySelection()
                            }
                            .disabled(detail.isLoading || detail.isSaving || detail.isSelectingSummaryVersion)
                        }
                    } else if detail.summaryVersionList == nil
                                && !detail.isLoadingSummaryVersions && !detail.isSelectingSummaryVersion {
                        Button("Retry loading versions") { Task { await detail.reloadSummaryVersions() } }
                            .disabled(detail.document == nil)
                    }
                }
                if detail.hasPendingSummarySelection, !detail.needsSummarySelectionReload,
                   !detail.isSelectingSummaryVersion {
                    Text("Retrying reuses the original selection request.")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                }
                if detail.summaryVersionList?.legacyProvenanceUnknown == true {
                    Text("Legacy summary · provenance unknown")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                }
                if !detail.isLoadingSummaryVersions, detail.summaryVersions.isEmpty,
                   detail.summaryVersionError == nil {
                    Text("No retained summary versions.")
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
                ForEach(detail.summaryVersions) { version in
                    summaryVersionRow(version)
                }
                if let preview = detail.summaryPreview {
                    ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m) {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                            HStack {
                                Text("Preview · \(preview.version.versionID)")
                                    .scarecrowFont(.caption.monospaced())
                                Spacer()
                                Text(preview.version.stale ? "Stale input" : "Current input")
                                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                            }
                            ScarecrowSummaryMarkdownView(markdown: preview.text)
                        }
                    }
                    .accessibilityIdentifier("scarecrow.summaryVersion.preview.content")
                }
            }
            .padding(.top, ScarecrowDesign.Spacing.s)
        } label: {
            HStack {
                Text("Summary versions")
                Spacer()
                if let list = detail.summaryVersionList {
                    Text("\(list.versions.count)").scarecrowFont(.caption.monospaced())
                        .foregroundStyle(Color.scarecrowTextMuted)
                }
            }
        }
        .accessibilityIdentifier("scarecrow.summaryVersion.browser")
    }

    private func summaryVersionRow(_ version: ScarecrowSummaryVersion) -> some View {
        ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                HStack(alignment: .firstTextBaseline) {
                    Text(version.origin.capitalized).scarecrowFont(.caption.weight(.medium))
                    Spacer()
                    if version.selected {
                        Text("Selected").scarecrowFont(.caption).foregroundStyle(Color.scarecrowAccent)
                    }
                }
                Text(version.versionID).scarecrowFont(.caption.monospaced()).textSelection(.enabled)
                Text(version.stale ? "Out of date after transcript changes" : "Matches current input")
                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                if let parent = version.parent {
                    Text(parent.versionID.map { "Based on \(parent.origin): \($0)" }
                         ?? "Based on \(parent.origin) summary")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                }
                Text(Self.qualificationLabel(version.qualification))
                    .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                let available = version.derivatives.filter(\.available).map(\.name)
                if !available.isEmpty {
                    Text("Available files: \(available.joined(separator: ", "))")
                        .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                }
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Button("Preview") { Task { await detail.previewSummaryVersion(version.versionID) } }
                    .disabled(detail.isLoadingSummaryVersions || detail.isLoadingSummaryPreview
                                  || detail.isSelectingSummaryVersion || detail.needsSummarySelectionReload)
                        .accessibilityIdentifier("scarecrow.summaryVersion.preview.\(version.versionID)")
                    let canRetry = detail.canRetrySummarySelection(version.versionID)
                    Button(canRetry ? "Retry selection" : version.selected ? "Selected" : "Select version") {
                        Task { await detail.selectSummaryVersion(version.versionID) }
                    }
                    .disabled(canRetry ? false : !detail.canSelectSummaryVersion(version.versionID))
                    .accessibilityIdentifier("scarecrow.summaryVersion.select.\(version.versionID)")
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                ScarecrowSummaryRequestView(detail: detail, version: version)
            }
        }
    }

    private static func qualificationLabel(_ value: ScarecrowSummaryVersionQualification) -> String {
        let receipt = value.loaded ? "Runtime receipt loaded" : "Runtime receipt absent"
        let synthetic = value.synthetic.map { $0 ? "Synthetic: yes" : "Synthetic: no" }
            ?? "Synthetic evidence: not recorded"
        return "\(receipt) · \(synthetic)"
    }

    private var actions: some View {
        HStack {
            Button("Reload") { if let row = detail.row { Task { await detail.select(row) } } }
                .disabled(detail.isLoading || detail.isSaving)
            Button("Change history") { showsHistory.toggle() }
            Button("Export…") { showsExport = true }.disabled(!detail.canExport || detail.exportModel == nil)
            Button("Create Report…") { showsReport = true }.disabled(!detail.canExport || detail.reportModel == nil)
            ScarecrowRecordingInlineUndoControl(detail: detail)
        }.buttonStyle(ScarecrowMacActionButtonStyle())
    }
    @ViewBuilder
    private var archivedParticipants: some View {
        if let bridge = participantBridge {
            if editingParticipants {
                ScarecrowParticipantRowsEditor(rows: $participantRows, enabled: !savingParticipants,
                                               organizationEnabled: true, metadataOnly: true)
                if let participantError { notice(participantError) }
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
                if let participantError { notice(participantError) }
            }
        }
    }
    private func notice(_ text: String) -> some View {
        Text(text).scarecrowFont(.callout).foregroundStyle(Color.scarecrowError).textSelection(.enabled)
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

/// Shared label whose wrapping can be measured without seizing the screen.
struct ScarecrowRecordingHistoryHorizonView: View {
    let metadata: ScarecrowRecordingHistoryMetadata
    var body: some View {
        Text(metadata.statusText).scarecrowFont(.caption)
            .fixedSize(horizontal: false, vertical: true)
            .accessibilityIdentifier("scarecrow.recording.history.horizon")
    }
}
