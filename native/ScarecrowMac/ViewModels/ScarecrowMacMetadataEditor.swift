import Combine
import Foundation

/// The draft behind the Rename and Edit Details sheet, kept apart from the view so a failed
/// save is provably retryable: the draft and the open sheet survive until a save lands.
@MainActor
final class ScarecrowMacMetadataEditor: ObservableObject {
    enum Field { case title, details }

    @Published private(set) var row: ScarecrowMacRecordingRow?
    @Published private(set) var field: Field = .title
    @Published var draft = ""
    private var presentation = 0

    var isPresented: Bool { row != nil }

    func beginRename(_ row: ScarecrowMacRecordingRow) {
        draft = row.displayTitle ?? ""
        field = .title
        self.row = row
    }

    func beginEditDetails(_ row: ScarecrowMacRecordingRow) {
        draft = row.details ?? ""
        field = .details
        self.row = row
    }

    /// Called when the sheet appears: a save still in flight from an earlier presentation
    /// no longer closes this one.
    func presentationStarted() { presentation += 1 }

    func close() {
        row = nil
        draft = ""
    }

    /// Saves the draft into the field being edited and closes the editor only when it landed
    /// and the same recording and exact text are still showing. A refusal leaves the draft as typed.
    @discardableResult
    func save(using recordings: ScarecrowMacRecordingsViewModel) async -> Bool {
        guard let row, recordings.metadataSavingSessionID == nil else { return false }
        let editingTitle = field == .title
        let submitted = draft
        let started = presentation
        let saved = await recordings.saveMetadata(
            sessionID: row.id,
            displayTitle: editingTitle ? submitted : row.displayTitle,
            details: editingTitle ? row.details : submitted, editingTitle: editingTitle)
        guard started == presentation, self.row?.id == row.id, draft == submitted else { return false }
        if saved { close() }
        return saved
    }
}
