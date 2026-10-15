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
    /// Read-only shadow candidates for an entry id; nil when none are offered.
    var shadowSuggestions: ((String) -> [ScarecrowShadowSuggestion])?
    var readingAnchor: Binding<String?>?
    var participantBridge: (any ScarecrowBridgeServing)?
    @State private var participantRows = ScarecrowParticipantRows()
    @State private var participantError: String?
    @State private var savingParticipants = false
    @State private var editingParticipants = false
    @State private var editing = false
    @State private var showsHistory = false
    @State private var exportError: String?
    @State private var pendingLegacyReprocess: ScarecrowMacRecordingRow?


    init(detail: ScarecrowRecordingDetailViewModel, back: @escaping () -> Void,
         recover: @escaping (ScarecrowMacRecordingRow) -> Void, editing: Bool = false, runtimeState: ScarecrowBridgeRuntimeState = .idle,
         readingAnchor: Binding<String?>? = nil, participantBridge: (any ScarecrowBridgeServing)? = nil,
         voiceReview: ((String) -> ScarecrowVoiceReviewViewModel?)? = nil,
         shadowSuggestions: ((String) -> [ScarecrowShadowSuggestion])? = nil) {
        self.readingAnchor = readingAnchor
        self.participantBridge = participantBridge
        self.voiceReview = voiceReview
        self.shadowSuggestions = shadowSuggestions
        self.detail = detail; self.back = back; self.recover = recover; self.runtimeState = runtimeState
        _editing = State(initialValue: editing)
    }

    var body: some View {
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
                if row.processingState != .complete {
                    Text(Self.recoveryContext(for: row))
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
            if let error = exportError { notice(error) }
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
                if detail.selectedTab == "Summary" {
                    if document.selectedSummaryVersionID != nil || !(document.summaryText ?? "").isEmpty {
                        Text(document.selectedSummaryVersionID != nil ? (document.selectedSummaryStale ? "Selected verified summary · out of date after transcript changes" : "Selected verified summary · current input") : "Legacy original-source snapshot · unknown provenance")
                            .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                    }
                    if let summary = document.summaryText, !summary.isEmpty {
                        ScarecrowSummaryMarkdownView(markdown: summary)
                    } else { Text("No summary is available. The transcript remains available.") }
                    summaryVersionsBrowser
                } else {
                    ScrollView {
                        transcript.scrollTargetLayout()
                    }.frame(minHeight: 240, maxHeight: 600)
                     .scrollPosition(id: readingAnchor ?? .constant(nil), anchor: .top)
                    archivedParticipants
                    if let voiceReview {
                        ForEach(speakerLabels(document), id: \.self) { label in
                            if let model = voiceReview(label) {
                                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                                    Text(label).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                                    ScarecrowVoiceReviewView(model: model, suggestions: labelSuggestions(document, label))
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
                        Button("Undo last change") { Task { await detail.undo() } }
                            .disabled(!detail.canUndo)
                    }
                }
            } else if !detail.isLoading {
                Text("Verified recording text is unavailable.").foregroundStyle(Color.scarecrowTextSecondary)
                if let summary = detail.sourceSummary {
                    Text("Original-source snapshot · correction state unavailable").scarecrowFont(.caption)
                    ScarecrowSummaryMarkdownView(markdown: summary)
                } else { Text("No summary is available.").scarecrowFont(.caption) }
            }
            if let explanation = detail.nonundoableExplanation {
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                    Text(explanation).fixedSize(horizontal: false, vertical: true)
                    Button("Save without undo history") { Task { await detail.acknowledgeNonundoableSave() } }
                    Button("Keep draft without saving") { detail.cancelNonundoableSave() }
                }
                .accessibilityIdentifier("scarecrow.recording.history.nonundoable")
            } else if detail.draft.mutationID != nil {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Button("Retry save") { Task { await detail.retrySave() } }.disabled(!detail.canRetrySave)
                    Button("Discard draft") { detail.discardDraft(); editing = false }.disabled(detail.isSaving || detail.isLoading)
                }.buttonStyle(ScarecrowMacActionButtonStyle())
            }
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
        case .legacyUnavailable(let reason), .unavailable(let reason): return reason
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

    /// Distinct read-only speaker suggestions across the entries spoken as `label`.
    private func labelSuggestions(_ document: ScarecrowRecordingDocument, _ label: String) -> [ScarecrowShadowSuggestion] {
        guard let shadowSuggestions else { return [] }
        var seen = Set<String>()
        return document.entries.filter { $0.speaker == label }
            .flatMap { shadowSuggestions($0.id) }
            .filter { $0.kind == .speaker && $0.status == .suggested && seen.insert($0.headline).inserted }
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
            Button("Export text") { export() }.disabled(!detail.canExport)
        }.buttonStyle(ScarecrowMacActionButtonStyle())
    }
    private var transcript: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            if detail.entries.isEmpty { Text("No transcript entries.") }
            ForEach(detail.entries) { entry in
                ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m) {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                        HStack {
                            Text(Self.elapsed(entry.elapsed)).scarecrowFont(.caption.monospaced())
                            if let speaker = entry.speaker {
                                Text(speaker).scarecrowFont(.caption.weight(.medium))
                                    .foregroundStyle(Self.speakerColor(speaker))
                                    .padding(.horizontal, 6).padding(.vertical, 2)
                                    .background(Self.speakerColor(speaker).opacity(0.12), in: RoundedRectangle(cornerRadius: 4))
                            }
                            Text(Self.sourceLabel(entry.source)).scarecrowFont(.caption.monospaced())
                                .foregroundStyle(Self.sourceColor(entry.source))
                            if entry.isModified { Text("Corrected").scarecrowFont(.caption) }
                        }
                        if editing && detail.canEdit {
                            TextEditor(text: Binding(get: { detail.draft.texts[entry.id] ?? entry.text },
                                set: { detail.setText($0, entry: entry) }))
                                .frame(minHeight: 72).accessibilityLabel("Edit transcript wording")
                        } else { Text(entry.text).frame(maxWidth: .infinity, alignment: .leading) }
                        if let shadowSuggestions {
                            ScarecrowShadowSuggestionList(suggestions: shadowSuggestions(entry.id))
                        }
                    }
                }.id(entry.id)
            }
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                Text("Notes & Tasks").scarecrowFont(.headline)
                ForEach(detail.notes) { note in
                    HStack(alignment: .top) {
                        Text(detail.document?.correctionStateAvailable == false ? "Annotation" : note.tag == "TASK" ? "Task" : "Note").scarecrowFont(.caption.monospaced()).foregroundStyle(Color.scarecrowAccent)
                        if editing && detail.canEdit {
                            TextEditor(text: Binding(get: { detail.draft.texts[note.id] ?? note.text },
                                set: { detail.setText($0, entry: note) })).frame(minHeight: 60)
                                .accessibilityLabel("Edit archived note wording")
                        } else { Text(note.text) }
                    }
                }
                if editing && detail.canEdit {
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        ForEach(["NOTE", "TASK"], id: \.self) { option in
                            Button(option == "TASK" ? "Task" : "Note") { detail.setTag(option) }
                                .buttonStyle(ScarecrowMacActionButtonStyle(
                                    emphasis: detail.draft.tag == option ? .prominent : .standard))
                                .accessibilityAddTraits(detail.draft.tag == option ? [.isSelected] : [])
                                .accessibilityIdentifier("scarecrow.recording.annotation.\(option.lowercased())")
                        }
                    }
                    .accessibilityElement(children: .contain)
                    .accessibilityLabel("Annotation type")
                    TextEditor(text: Binding(get: { detail.draft.note }, set: { detail.setNote($0) }))
                        .frame(minHeight: 60).accessibilityLabel("Add an archived note or task")
                }
            }
            if editing || detail.hasDraft {
                HStack {
                    Button("Save changes") { Task { await detail.save(); if !detail.hasDraft { editing = false } } }
                        .disabled(!detail.canEdit || !detail.hasDraft)
                    Button("Cancel") { detail.cancel(); editing = false }
                        .disabled(detail.isSaving || detail.draft.mutationID != nil)
                }.buttonStyle(ScarecrowMacActionButtonStyle())
            } else {
                Button("Edit wording & notes") { editing = true }.disabled(!detail.canEdit)
                    .buttonStyle(ScarecrowMacActionButtonStyle())
            }
            Text("Legacy HTML, PDF and reports remain original-source snapshots. Selected summary freshness follows its verified input digest.")
                .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
        }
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
    private func export() {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = "\(detail.row?.canonicalDirectoryName ?? "recording")-corrected.txt"
        guard panel.runModal() == .OK, let url = panel.url else { return }
        do { try detail.exportText(to: url); exportError = nil }
        catch { exportError = error.localizedDescription }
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
    private static func speakerColor(_ speaker: String) -> Color {
        Color.scarecrowSpeakerColor(forName: speaker)
    }
    private static func sourceLabel(_ source: String) -> String {
        switch ScarecrowTranscriptLane(source: source) {
        case .microphone: "MIC"
        case .system: "SYS"
        case .event: source.uppercased()
        }
    }
    private static func sourceColor(_ source: String) -> Color {
        switch ScarecrowTranscriptLane(source: source) {
        case .microphone: Color(red: 0.48, green: 0.65, blue: 0.79)
        case .system: Color.scarecrowAccent.opacity(0.7)
        case .event: Color.scarecrowTextMuted
        }
    }
    private static func elapsed(_ value: Double) -> String {
        let seconds = max(0, Int(value))
        return String(format: "%02d:%02d", seconds / 60, seconds % 60)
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
