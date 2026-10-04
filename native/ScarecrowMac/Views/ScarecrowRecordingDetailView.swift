import AppKit
import SwiftUI
import ScarecrowShared

struct ScarecrowRecordingDetailView: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    let back: () -> Void
    let runtimeState: ScarecrowBridgeRuntimeState
    let recover: (ScarecrowMacRecordingRow) -> Void
    @State private var editing = false
    @State private var showsHistory = false
    @State private var exportError: String?


    init(detail: ScarecrowRecordingDetailViewModel, back: @escaping () -> Void,
         recover: @escaping (ScarecrowMacRecordingRow) -> Void, editing: Bool = false, runtimeState: ScarecrowBridgeRuntimeState = .idle) {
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
                Text(row.displayTitle ?? row.recordedAt.formatted(date: .abbreviated, time: .shortened)).font(.title2)
                Text(row.canonicalDirectoryName).font(.caption.monospaced()).foregroundStyle(Color.scarecrowTextMuted)
                Text(row.processingState.libraryLabel).foregroundStyle(Color.scarecrowTextSecondary)
                if let details = row.details { Text(details).foregroundStyle(Color.scarecrowTextSecondary) }
                if let phase = row.processingPhase { Text("Phase: \(phase)").font(.caption) }
                if row.processingState != .complete {
                    Text("This recording is read-only while active, processing, or awaiting recovery.")
                    if row.enabledActions.contains(.recover) {
                        Button(Self.recoveryLabel(row.processingState)) { recover(row) }.buttonStyle(ScarecrowMacActionButtonStyle())
                            .disabled(runtimeState == .processing)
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
                    DisclosureGroup("Retained corrections") { Text(retained).font(.caption.monospaced()).textSelection(.enabled) }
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
                            .font(.caption).foregroundStyle(Color.scarecrowTextMuted)
                    }
                    if let summary = document.summaryText, !summary.isEmpty {
                        ScarecrowSummaryMarkdownView(markdown: summary)
                    } else { Text("No summary is available. The transcript remains available.") }
                } else {
                    transcript
                }
                if showsHistory {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                        Text("Change history").font(.headline)
                        if !document.historyComplete { Text("History is incomplete and read-only for this reader.") }
                        else if let metadata = document.historyMetadata {
                            ScarecrowRecordingHistoryHorizonView(metadata: metadata)
                        } else if document.history.isEmpty { Text("No saved changes.") }
                        ForEach(document.history, id: \.revision) { entry in
                            Text("Revision \(entry.revision) · \(entry.action) · \(entry.timestamp.formatted())").font(.caption)
                        }
                        Button("Undo last change") { Task { await detail.undo() } }
                            .disabled(!detail.canUndo)
                    }
                }
            } else if !detail.isLoading {
                Text("Verified recording text is unavailable.").foregroundStyle(Color.scarecrowTextSecondary)
                if let summary = detail.sourceSummary {
                    Text("Original-source snapshot · correction state unavailable").font(.caption)
                    ScarecrowSummaryMarkdownView(markdown: summary)
                } else { Text("No summary is available.").font(.caption) }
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
        .accessibilityIdentifier("scarecrow.recording.detail")
    }

    private var navigation: some View {
        Button("Back to Recordings", systemImage: "chevron.left", action: back)
            .buttonStyle(ScarecrowMacActionButtonStyle())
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
                            Text(Self.elapsed(entry.elapsed)).font(.caption.monospaced())
                            if let speaker = entry.speaker {
                                Text(speaker).font(.caption.weight(.medium))
                                    .foregroundStyle(Self.speakerColor(speaker))
                                    .padding(.horizontal, 6).padding(.vertical, 2)
                                    .background(Self.speakerColor(speaker).opacity(0.12), in: RoundedRectangle(cornerRadius: 4))
                            }
                            Text(Self.sourceLabel(entry.source)).font(.caption.monospaced())
                                .foregroundStyle(Self.sourceColor(entry.source))
                            if entry.isModified { Text("Corrected").font(.caption) }
                        }
                        if editing && detail.canEdit {
                            TextEditor(text: Binding(get: { detail.draft.texts[entry.id] ?? entry.text },
                                set: { detail.setText($0, entry: entry) }))
                                .frame(minHeight: 72).accessibilityLabel("Edit transcript wording")
                        } else { Text(entry.text).frame(maxWidth: .infinity, alignment: .leading) }
                    }
                }
            }
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                Text("Notes & Tasks").font(.headline)
                ForEach(detail.notes) { note in
                    HStack(alignment: .top) {
                        Text(detail.document?.correctionStateAvailable == false ? "Annotation" : note.tag == "TASK" ? "Task" : "Note").font(.caption.monospaced()).foregroundStyle(Color.scarecrowAccent)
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
                .font(.caption).foregroundStyle(Color.scarecrowTextMuted)
        }
    }
    private func notice(_ text: String) -> some View {
        Text(text).font(.callout).foregroundStyle(Color.scarecrowError).textSelection(.enabled)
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
    private static func speakerColor(_ speaker: String) -> Color {
        let palette = [Color(red: 0.56, green: 0.73, blue: 0.59),
                       Color(red: 0.82, green: 0.55, blue: 0.52),
                       Color(red: 0.71, green: 0.61, blue: 0.80)]
        let index = speaker.unicodeScalars.reduce(0) { ($0 + Int($1.value)) % palette.count }
        return palette[index]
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
        Text(metadata.statusText).font(.caption)
            .fixedSize(horizontal: false, vertical: true)
            .accessibilityIdentifier("scarecrow.recording.history.horizon")
    }
}
