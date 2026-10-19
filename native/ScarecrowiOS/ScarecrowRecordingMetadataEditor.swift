import Combine
import Foundation

/// The draft behind the iPhone Rename and Edit Details sheet, kept apart from the view so a
/// failed save is provably retryable: the sheet and the exact text survive until a save lands.
/// Mirrors the Mac `ScarecrowMacMetadataEditor`.
@MainActor
public final class ScarecrowRecordingMetadataEditor: ObservableObject {
    public enum Field: Sendable { case title, details }

    public struct Target: Identifiable, Equatable {
        public let recording: ScarecrowRecordingCatalogItem
        public let field: Field
        public var id: String { recording.sessionID }
    }

    @Published public private(set) var target: Target?
    @Published public var draft = ""
    @Published public private(set) var isSaving = false
    @Published public private(set) var errorMessage: String?
    /// Bumped on every open and close, so a save that outlives its sheet cannot touch the next one.
    private var presentation = 0

    public init() {}

    public var isPresented: Bool { target != nil }

    public func begin(_ recording: ScarecrowRecordingCatalogItem, field: Field) {
        presentation += 1
        draft = (field == .title ? recording.displayTitle : recording.details) ?? ""
        errorMessage = nil
        isSaving = false
        target = Target(recording: recording, field: field)
    }

    public func close() {
        presentation += 1
        target = nil
        draft = ""
        errorMessage = nil
        isSaving = false
    }

    /// Saves the draft into the field being edited. Closes only after the save is confirmed;
    /// a refusal keeps the sheet open with the exact draft and an error. A submission while
    /// one is in flight is ignored.
    @discardableResult
    public func save(using model: ScarecrowiOSViewModel) async -> Bool {
        guard let target, !isSaving else { return false }
        let submitted = draft
        let started = presentation
        isSaving = true
        errorMessage = nil
        do {
            switch target.field {
            case .title:
                try await model.renameRecording(sessionID: target.recording.sessionID, title: submitted)
            case .details:
                try await model.editRecordingDetails(sessionID: target.recording.sessionID, details: submitted)
            }
        } catch {
            guard started == presentation else { return false }
            isSaving = false
            errorMessage = Self.failureMessage(for: target.field)
            return false
        }
        guard started == presentation else { return true }
        close()
        return true
    }

    public static func failureMessage(for field: Field) -> String {
        switch field {
        case .title: return "Couldn’t save the name. Your text is kept; tap Save to try again."
        case .details: return "Couldn’t save the details. Your text is kept; tap Save to try again."
        }
    }
}
