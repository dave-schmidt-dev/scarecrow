import SwiftUI
import ScarecrowShared

struct ScarecrowRecordingTranscriptSection: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            if detail.entries.isEmpty { Text("No transcript entries.") }
            ForEach(detail.entries) { entry in
                ScarecrowRecordingTranscriptRow(detail: detail, entry: entry)
            }
            ScarecrowRecoveredIntervalsView(intervals: detail.document?.recoveredIntervals ?? [])
            annotations
            Text("Legacy HTML, PDF and reports remain original-source snapshots. Selected summary freshness follows its verified input digest.")
                .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
        }
    }

    private var annotations: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text("Notes & Tasks").scarecrowFont(.headline)
            ForEach(detail.notes) { note in
                HStack(alignment: .top) {
                    Text(detail.document?.correctionStateAvailable == false ? "Annotation" : note.tag == "TASK" ? "Task" : "Note")
                        .scarecrowFont(.caption.monospaced()).foregroundStyle(Color.scarecrowAccent)
                    ScarecrowRecordingInlineEditor(detail: detail, kind: "transcript", text: note.text, entry: note)
                }
            }
            if let pending = detail.inlineDraft?.entry, pending.entryType == "note",
               !detail.notes.contains(where: { $0.id == pending.id }) {
                ScarecrowRecordingInlineEditor(detail: detail, kind: "transcript", text: "", entry: pending)
            }
            HStack {
                Button("Add note", systemImage: "plus") { detail.beginInlineNote() }
                Menu("Annotation type") {
                    Button("Add note") { detail.beginInlineNote() }
                    Button("Add archived task") { detail.beginInlineNote(tag: "TASK") }
                }.labelsHidden()
            }.buttonStyle(ScarecrowMacActionButtonStyle()).disabled(!detail.canEdit)
            ScarecrowRecordingTaskRowsEditor(detail: detail)
        }
    }
}

private struct ScarecrowRecordingTranscriptRow: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    let entry: ScarecrowRecordingEntry
    @State private var isHovering = false
    @FocusState private var removeFocused: Bool

    private var showsRemoveLine: Bool { isHovering || removeFocused }

    var body: some View {
        ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                HStack {
                    Text(ScarecrowSpeakerTurnRow.elapsedLabel(entry.elapsed)).scarecrowFont(.caption.monospaced())
                    if let speaker = entry.speaker {
                        Text(speaker).scarecrowFont(.caption.weight(.medium))
                            .foregroundStyle(Color.scarecrowSpeakerColor(forName: speaker))
                            .padding(.horizontal, 6).padding(.vertical, 2)
                            .background(Color.scarecrowSpeakerColor(forName: speaker).opacity(0.12), in: RoundedRectangle(cornerRadius: 4))
                    }
                    Text(ScarecrowSpeakerTurnRow.sourceLabel(entry.source)).scarecrowFont(.caption.monospaced())
                        .foregroundStyle(ScarecrowSpeakerTurnRow.sourceColor(entry.source))
                    ScarecrowRichReverseMarks(detail: detail, references: detail.references, entry: entry)
                    if entry.isModified { Text("Corrected").scarecrowFont(.caption) }
                }
                ScarecrowRecordingInlineEditor(detail: detail, kind: "transcript", text: entry.text, entry: entry)
            }
        }
        .overlay(alignment: .topTrailing) { removeLineButton }
        .contentShape(Rectangle())
        .onHover { isHovering = $0 }
        .contextMenu {
            Button { removeLine() } label: { Label("Remove line", systemImage: "minus.circle") }
                .disabled(!detail.canRemoveTranscriptLine(entry))
        }
        .id(entry.id)
    }

    @ViewBuilder private var removeLineButton: some View {
        Button(action: removeLine) {
            Image(systemName: "minus.circle")
                .foregroundStyle(showsRemoveLine ? Color.scarecrowTextSecondary : Color.clear)
                .padding(ScarecrowDesign.Spacing.xs)
                .background(showsRemoveLine ? Color.scarecrowBackground.opacity(0.9) : Color.clear, in: Circle())
        }
        .buttonStyle(.plain)
        .focused($removeFocused)
        .allowsHitTesting(showsRemoveLine)
        .disabled(!detail.canRemoveTranscriptLine(entry))
        .help("Remove line")
        .accessibilityLabel("Remove line")
        .accessibilityIdentifier("scarecrow.recording.removeLine.\(entry.id)")
    }

    private func removeLine() {
        Task { await detail.removeTranscriptLine(entry) }
    }
}
