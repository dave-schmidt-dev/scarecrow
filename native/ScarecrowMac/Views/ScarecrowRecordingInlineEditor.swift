import SwiftUI
import ScarecrowShared

/// One mounted editor shares its transaction with the detail model across focus changes.
struct ScarecrowRecordingInlineEditor: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    let kind: String
    let text: String
    var entry: ScarecrowRecordingEntry?
    var effectiveSpeakerParts: [ScarecrowRecordingEffectiveSpeakerPart] = []
    /// One summary body section (see `ScarecrowSummarySections`) instead of the whole body.
    var section: Int?
    @FocusState private var focused: Bool

    private var active: Bool {
        detail.inlineDraft?.kind == kind
            && detail.inlineDraft?.entryID == (entry?.id ?? section.map(ScarecrowSummarySections.draftID))
    }

    private func begin() {
        if let section { detail.beginSummarySection(section) } else { detail.beginInline(kind: kind, text: text, entry: entry) }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if active {
                TextEditor(text: Binding(get: { detail.inlineDraft?.text ?? text }, set: detail.setInlineText))
                    .frame(minHeight: kind == "summary" ? (section == nil ? 180 : 96) : 72)
                    .focused($focused)
                    .disabled(!detail.inlineCanType)
                    .accessibilityLabel("Edit \(entry?.entryType == "note" ? "archived note wording" : kind)")
                    .accessibilityIdentifier("scarecrow.recording.inline.\(kind).editor")
                    .onExitCommand { Task { await detail.escapeInline() } }
                    .onAppear { focused = true }
                    .onChange(of: focused) { _, value in
                        if !value { Task { await detail.flushInline(seal: true) } }
                    }
            } else {
                Group {
                    if kind == "transcript", let entry,
                       detail.verifiedRichArtifact != nil,
                       detail.richTranscript.highlightedEntry == entry.id,
                       let highlight = detail.richTranscript.highlightedRange {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                            let names = effectiveSpeakerParts.compactMap(\.speaker).joined(separator: " · ")
                            if !names.isEmpty { Text(names).scarecrowFont(.caption.weight(.medium)) }
                            ScarecrowRichTranscriptText(text: text, highlight: highlight)
                        }
                    } else if !effectiveSpeakerParts.isEmpty {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                            ForEach(Array(effectiveSpeakerParts.enumerated()), id: \.offset) { _, part in
                                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                                    if let speaker = part.speaker {
                                        Text(speaker).scarecrowFont(.caption.weight(.medium))
                                            .foregroundStyle(Color.scarecrowSpeakerColor(forName: speaker))
                                    }
                                    Text(part.text).textSelection(.enabled)
                                }
                                .padding(.leading, ScarecrowDesign.Spacing.s)
                            }
                        }
                    } else if kind == "summary", !text.isEmpty { ScarecrowSummaryMarkdownView(markdown: text) }
                    else { Text(text.isEmpty ? "Add \(kind)…" : text) }
                }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .contentShape(Rectangle())
                    .onTapGesture { begin() }
                    // Tab (with Full Keyboard Access) reaches the text and Space or Return
                    // starts the edit; a tap gesture alone was pointer-only.
                    .focusable()
                    .onKeyPress(keys: [.space, .return]) { _ in
                        begin()
                        return .handled
                    }
                    .accessibilityElement(children: .combine)
                    .accessibilityAddTraits(.isButton)
                    .accessibilityAction { begin() }
                    .accessibilityIdentifier("scarecrow.recording.inline.\(kind).text")
            }
        }
    }
}

struct ScarecrowRecordingInlineStatus: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if let status = detail.inlineStatus, !ScarecrowRecordingDetailViewModel.inlineQuietStatuses.contains(status) {
                Text(status).scarecrowFont(.caption)
                    .foregroundStyle(detail.inlineDraft?.blocked == true ? Color.scarecrowError : Color.scarecrowTextMuted)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.recording.inline.status")
            }
            if let draft = detail.inlineDraft, draft.blocked {
                HStack {
                    if draft.explanation != nil {
                        Button("Continue without Undo") { Task { await detail.retryInline(acknowledge: true) } }
                            .accessibilityIdentifier("scarecrow.recording.inline.acknowledge")
                    }
                    Button("Retry edit") { Task { await detail.retryInline() } }
                    Button("Cancel edit") { Task { await detail.cancelInlineTransaction() } }
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(draft.inFlight)
            }
        }
    }
}

/// The one quiet Saved status and Undo control, in the header actions row near the top.
struct ScarecrowRecordingInlineUndoControl: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel

    var body: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            if let status = detail.inlineStatus, ScarecrowRecordingDetailViewModel.inlineQuietStatuses.contains(status) {
                Text(status).scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                    .accessibilityIdentifier("scarecrow.recording.inline.status")
            }
            Button("Undo") { Task { await detail.undo() } }
                .disabled(!detail.canUndo)
                .accessibilityLabel("Undo last change")
                .accessibilityIdentifier("scarecrow.recording.inline.undo")
        }
    }
}
