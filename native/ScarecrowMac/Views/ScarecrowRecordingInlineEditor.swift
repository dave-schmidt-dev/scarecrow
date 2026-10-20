import AppKit
import SwiftUI
import ScarecrowShared

/// One mounted editor shares its transaction with the detail model across focus changes.
struct ScarecrowRecordingInlineEditor: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    let kind: String
    let text: String
    var entry: ScarecrowRecordingEntry?
    @FocusState private var focused: Bool

    private var active: Bool {
        detail.inlineDraft?.kind == kind && detail.inlineDraft?.entryID == entry?.id
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if active {
                TextEditor(text: Binding(get: { detail.inlineDraft?.text ?? text }, set: detail.setInlineText))
                    .frame(minHeight: kind == "summary" ? 180 : 72)
                    .focused($focused)
                    .disabled(!detail.inlineCanType)
                    .accessibilityLabel(kind == "tasks" ? "Edit tasks, one per line" : "Edit \(entry?.entryType == "note" ? "archived note wording" : kind)")
                    .accessibilityIdentifier("scarecrow.recording.inline.\(kind).editor")
                    .onExitCommand { Task { await detail.escapeInline() } }
                    .onAppear { focused = true }
                    .onChange(of: focused) { _, value in
                        if !value { Task { await detail.flushInline(seal: true) } }
                    }
            } else {
                Text(text.isEmpty ? (kind == "tasks" ? "Add tasks…" : "Add \(kind)…") : text)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .contentShape(Rectangle())
                    .onTapGesture { detail.beginInline(kind: kind, text: text, entry: entry) }
                    // Tab (with Full Keyboard Access) reaches the text and Space or Return
                    // starts the edit; a tap gesture alone was pointer-only.
                    .focusable()
                    .onKeyPress(keys: [.space, .return]) { _ in
                        detail.beginInline(kind: kind, text: text, entry: entry)
                        return .handled
                    }
                    .accessibilityAddTraits(.isButton)
                    .accessibilityAction { detail.beginInline(kind: kind, text: text, entry: entry) }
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
        // Leaving the app or the window seals an open edit, like blur does.
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didResignActiveNotification)) { _ in
            Task { await detail.sealInlineOnResign() }
        }
        .onReceive(NotificationCenter.default.publisher(for: NSWindow.didResignKeyNotification)) { _ in
            Task { await detail.sealInlineOnResign() }
        }
    }
}
