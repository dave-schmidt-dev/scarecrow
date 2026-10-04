import Foundation
import SwiftUI

/// Archive state is independent of Capture and keeps failed drafts per library address.
@MainActor
final class ScarecrowRecordingDetailViewModel: ObservableObject {
    typealias Load = (String) async throws -> ScarecrowRecordingDocument
    typealias Edit = (String, String, Int, String, [ScarecrowRecordingEntryEdit]) async throws -> ScarecrowRecordingMutationReceipt
    typealias Undo = (String, Int, String) async throws -> ScarecrowRecordingMutationReceipt
    struct Draft {
        var texts: [String: String] = [:]
        var note = ""
        var tag = "NOTE"
        var mutationID: String?
        var requestDigest: String?
        var baseRevision: Int?
        var baseSHA: String?
        var retryRejected = false
        var pendingEdits: [ScarecrowRecordingEntryEdit] = []
    }
    @Published private(set) var nonundoableExplanation: String?
    private var acknowledgedEdit: ((String, String, Int, String, [ScarecrowRecordingEntryEdit]) async throws -> ScarecrowRecordingMutationReceipt)?
    private var acknowledgesNonundoable = false
    @Published var selectedTab = "Transcript"
    @Published private(set) var row: ScarecrowMacRecordingRow?
    @Published private(set) var document: ScarecrowRecordingDocument?
    @Published private(set) var sourceSummary: String?
    @Published private(set) var isLoading = false
    @Published private(set) var isSaving = false
    @Published private(set) var errorMessage: String?
    @Published private(set) var draft = Draft()
    private var drafts: [String: Draft] = [:]
    private static let definiteRejectionCodes: Set<String> = [
        "stale", "invalid_state", "document_validation", "document_capacity", "invalid_command"
    ]
    private var generation = 0
    private var summaryLoader: ((ScarecrowMacRecordingRow) async throws -> String?)?
    private var namespace = "synthetic"
    private var load: Load
    private var edit: Edit
    private var undoOperation: Undo

    init(client: ScarecrowRecordingDocumentClient) {
        namespace = client.recordingsDirectory.standardizedFileURL.path
        let loader = ScarecrowMacArtifactLoader(recordingsDirectory: client.recordingsDirectory)
        summaryLoader = { row in
            guard let artifact = row.artifacts.first(where: { $0.kind == .summary }) else { return nil }
            return (try await loader.load(artifact)).text
        }
        load = { try await client.loadDocument(sessionID: $0) }
        acknowledgedEdit = { try await client.applyEdits(sessionID: $0, mutationID: $1,
            expectedRevision: $2, expectedSourceSHA256: $3, edits: $4, acknowledgeNonundoable: true) }
        edit = { try await client.applyEdits(sessionID: $0, mutationID: $1,
            expectedRevision: $2, expectedSourceSHA256: $3, edits: $4) }
        undoOperation = { try await client.undo(sessionID: $0, expectedRevision: $1,
            expectedSourceSHA256: $2) }
    }

    init(load: @escaping Load, edit: @escaping Edit, undo: @escaping Undo) {
        self.load = load; self.edit = edit; undoOperation = undo
    }

    var canEdit: Bool {
        guard let row, let document else { return false }
        return row.processingState == .complete && !document.isReadOnly && !document.hasConflict
            && document.correctionStateAvailable && document.historyComplete
            && !document.sourceSHA256.isEmpty && !isLoading && !isSaving
            && draft.mutationID == nil
    }
    var hasDraft: Bool { !draft.texts.isEmpty || !draft.note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || draft.mutationID != nil }
    var canExport: Bool {
        document != nil && document?.hasConflict == false && document?.correctionStateAvailable == true
            && document?.historyComplete == true && !isLoading && !isSaving && draft.mutationID == nil
    }
    var canRetrySave: Bool {
        row?.processingState == .complete && draft.mutationID != nil && !draft.pendingEdits.isEmpty
            && (document.map { !$0.isReadOnly && $0.correctionStateAvailable && $0.historyComplete } ?? true)
            && draft.baseRevision != nil && draft.baseSHA != nil && !draft.retryRejected && !isLoading && !isSaving
    }
    var entries: [ScarecrowRecordingEntry] {
        document?.entries.filter { !$0.isDeleted && $0.entryType == "transcript" } ?? []
    }
    var notes: [ScarecrowRecordingEntry] {
        var seen = Set<String>()
        return document?.entries.filter {
            !$0.isDeleted && $0.entryType == "note" && seen.insert($0.annotationID ?? $0.id).inserted
        } ?? []
    }
    var retainedCorrections: String? {
        guard let data = document?.retainedCorrectionsData,
              let object = try? JSONSerialization.jsonObject(with: data) as? [[String: Any]],
              !object.isEmpty, let pretty = try? JSONSerialization.data(withJSONObject: object, options: [.prettyPrinted, .sortedKeys])
        else { return nil }
        return String(data: pretty, encoding: .utf8)
    }

    private func draftKey(_ address: String) -> String { namespace + "/" + address }

    func reconfigure(client: ScarecrowRecordingDocumentClient) {
        if let row { drafts[draftKey(row.canonicalDirectoryName)] = draft }
        generation += 1
        nonundoableExplanation = nil; acknowledgesNonundoable = false
        row = nil; document = nil; sourceSummary = nil; draft = Draft(); errorMessage = nil; isLoading = false; isSaving = false
        namespace = client.recordingsDirectory.standardizedFileURL.path
        let loader = ScarecrowMacArtifactLoader(recordingsDirectory: client.recordingsDirectory)
        summaryLoader = { row in
            guard let artifact = row.artifacts.first(where: { $0.kind == .summary }) else { return nil }
            return (try await loader.load(artifact)).text
        }
        load = { try await client.loadDocument(sessionID: $0) }
        acknowledgedEdit = { try await client.applyEdits(sessionID: $0, mutationID: $1,
            expectedRevision: $2, expectedSourceSHA256: $3, edits: $4, acknowledgeNonundoable: true) }
        edit = { try await client.applyEdits(sessionID: $0, mutationID: $1,
            expectedRevision: $2, expectedSourceSHA256: $3, edits: $4) }
        undoOperation = { try await client.undo(sessionID: $0, expectedRevision: $1, expectedSourceSHA256: $2) }
    }

    func updateRow(_ row: ScarecrowMacRecordingRow) {
        guard self.row?.canonicalDirectoryName == row.canonicalDirectoryName else { return }
        self.row = row
    }

    func select(_ row: ScarecrowMacRecordingRow?) async {
        if let old = self.row { drafts[draftKey(old.canonicalDirectoryName)] = draft }
        generation += 1
        nonundoableExplanation = nil; acknowledgesNonundoable = false
        let token = generation
        self.row = row; document = nil; sourceSummary = nil; errorMessage = nil; isSaving = false
        draft = row.flatMap { drafts[draftKey($0.canonicalDirectoryName)] } ?? Draft()
        guard let row else { isLoading = false; return }
        isLoading = true
        do {
            let loaded = try await load(row.canonicalDirectoryName)
            guard generation == token else { return }
            guard loaded.sessionID == row.canonicalDirectoryName else { throw ScarecrowBridgeClientError.invalidFrame }
            document = loaded
            reconcileDraft(loaded)
        } catch {
            guard generation == token else { return }
            errorMessage = error.localizedDescription
            if let summaryLoader, let bridgeError = error as? ScarecrowBridgeClientError,
               case .unsupportedDocuments = bridgeError {
                do {
                    let summary = try await summaryLoader(row)
                    guard generation == token else { return }
                    sourceSummary = summary
                } catch {
                    guard generation == token else { return }
                    errorMessage = "Recording text and summary could not be loaded. \(error.localizedDescription)"
                }
            }
        }
        if generation == token { isLoading = false }
    }

    func setText(_ text: String, entry: ScarecrowRecordingEntry) {
        guard canEdit else { return }
        anchorDraft()
        if text == entry.text { draft.texts.removeValue(forKey: entry.id) }
        else { draft.texts[entry.id] = text }
        clearEmptyAnchor()
    }
    func setNote(_ text: String) { guard canEdit else { return }; anchorDraft(); draft.note = text; clearEmptyAnchor() }
    func setTag(_ tag: String) { guard canEdit else { return }; draft.tag = tag }
    func cancel() {
        guard !isSaving, draft.mutationID == nil else { return }
        draft = Draft()
        if let row { drafts.removeValue(forKey: draftKey(row.canonicalDirectoryName)) }
    }
    func discardDraft() {
        guard !isSaving, !isLoading else { return }
        let pending = draft.mutationID != nil
        draft = Draft()
        if let row { drafts.removeValue(forKey: draftKey(row.canonicalDirectoryName)) }
        if pending {
            generation += 1; document = nil
            errorMessage = "Draft discarded locally. Reload to check the previous save outcome before editing or exporting."
        }
    }
    private func clearEmptyAnchor() {
        if !hasDraft { draft.baseRevision = nil; draft.baseSHA = nil }
    }
    private func anchorDraft() {
        if draft.baseRevision == nil {
            draft.baseRevision = document?.revision; draft.baseSHA = document?.sourceSHA256
        }
    }
    private func reconcileDraft(_ loaded: ScarecrowRecordingDocument) {
        clearEmptyAnchor()
        if let mutationID = draft.mutationID,
           loaded.receipts.contains(where: { $0.mutationID == mutationID && $0.ok
               && $0.requestDigest != nil && $0.requestDigest == draft.requestDigest
               && $0.sourceSHA256 == draft.baseSHA && $0.revision == (draft.baseRevision ?? -1) + 1 }) {
            draft = Draft()
            if let row { drafts.removeValue(forKey: draftKey(row.canonicalDirectoryName)) }
        } else if hasDraft, let revision = draft.baseRevision,
                  revision != loaded.revision || draft.baseSHA != loaded.sourceSHA256 {
            errorMessage = "The recording changed. Your draft is retained; copy it before cancelling and editing the current version."
        }
    }

    func save() async {
        guard canEdit, let row, let doc = document, hasDraft else { return }
        guard draft.baseRevision == doc.revision, draft.baseSHA == doc.sourceSHA256 else {
            errorMessage = "Draft belongs to an older source or revision. It has been retained."
            return
        }
        var edits = doc.entries.compactMap { entry -> ScarecrowRecordingEntryEdit? in
            guard let text = draft.texts[entry.id] else { return nil }
            return .init(entryID: entry.id, expectedDigest: entry.sourceDigest, text: text,
                tag: entry.tag, entryType: entry.entryType)
        }
        if !draft.note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            edits.append(.init(entryID: "sidecar_note_\(UUID().uuidString)", text: draft.note,
                tag: draft.tag, entryType: "note", elapsed: doc.entries.last?.elapsed ?? 0, source: "sidecar"))
        }
        guard !edits.isEmpty else { return }
        nonundoableExplanation = nil; acknowledgesNonundoable = false
        let mutationID = UUID().uuidString
        draft.mutationID = mutationID; draft.pendingEdits = edits
        draft.requestDigest = try? ScarecrowRecordingIntent.edit(edits, revision: doc.revision, source: doc.sourceSHA256)
        drafts[draftKey(row.canonicalDirectoryName)] = draft
        await submitPendingSave(isRetry: false)
    }

    func retrySave() async {
        guard canRetrySave else { return }
        await submitPendingSave(isRetry: true)
    }

    private func submitPendingSave(isRetry: Bool) async {
        guard let row, let mutationID = draft.mutationID, let revision = draft.baseRevision,
              let sourceSHA = draft.baseSHA else { return }
        let edits = draft.pendingEdits
        let intent = try? ScarecrowRecordingIntent.edit(edits, revision: revision, source: sourceSHA,
            acknowledge: acknowledgesNonundoable)
        guard let intent else { return }
        draft.requestDigest = intent
        drafts[draftKey(row.canonicalDirectoryName)] = draft
        let token = generation
        isSaving = true; errorMessage = nil
        var receivedAcceptedReceipt = false
        do {
            let operation = acknowledgesNonundoable ? (acknowledgedEdit ?? edit) : edit
            let receipt = try await operation(row.canonicalDirectoryName, mutationID, revision, sourceSHA, edits)
            nonundoableExplanation = nil; acknowledgesNonundoable = false
            receivedAcceptedReceipt = true
            guard receipt.requestDigest == intent else { throw ScarecrowBridgeClientError.invalidFrame }
            let loaded = try await load(row.canonicalDirectoryName)
            guard generation == token else { return }
            guard loaded.sessionID == row.canonicalDirectoryName, loaded.revision >= receipt.revision,
                  loaded.sourceSHA256 == receipt.sourceSHA256,
                  loaded.receipts.contains(where: { $0.mutationID == mutationID && $0.ok && $0.requestDigest == intent }) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            document = loaded; reconcileDraft(loaded)
        } catch {
            guard generation == token else { return }
            if !receivedAcceptedReceipt,
               let bridgeError = error as? ScarecrowBridgeClientError,
               case .commandFailed(let message, let code) = bridgeError,
               code == "document_capacity", message.contains("Acknowledge this explanation") {
                nonundoableExplanation = message
                acknowledgesNonundoable = false
                errorMessage = nil
            } else if !receivedAcceptedReceipt, !isRetry,
               let bridgeError = error as? ScarecrowBridgeClientError,
               case .commandFailed(_, let code) = bridgeError,
               let code, Self.definiteRejectionCodes.contains(code) {
                draft.mutationID = nil; draft.pendingEdits = []; document = nil
                drafts[draftKey(row.canonicalDirectoryName)] = draft
                errorMessage = "Save was rejected. Your draft is retained. Reload before resolving a revision or source conflict. \(error.localizedDescription)"
            } else {
                if isRetry, !receivedAcceptedReceipt,
                   let bridgeError = error as? ScarecrowBridgeClientError,
                   case .commandFailed(_, let code) = bridgeError,
                   let code, Self.definiteRejectionCodes.contains(code) {
                    draft.retryRejected = true
                    drafts[draftKey(row.canonicalDirectoryName)] = draft
                }
                errorMessage = draft.retryRejected
                    ? "Retry was rejected. Copy the retained draft or use Discard draft; reload may still reconcile a matching receipt. \(error.localizedDescription)"
                    : "Save outcome needs reconciliation. Your draft is retained. Reload to check durable history. \(error.localizedDescription)"
            }
        }
        if generation == token { isSaving = false }
    }

    func acknowledgeNonundoableSave() async {
        guard nonundoableExplanation != nil, acknowledgedEdit != nil, canRetrySave else { return }
        acknowledgesNonundoable = true
        await submitPendingSave(isRetry: true)
    }

    func cancelNonundoableSave() {
        nonundoableExplanation = nil; acknowledgesNonundoable = false
        draft.mutationID = nil; draft.pendingEdits = []
        if let row { drafts[draftKey(row.canonicalDirectoryName)] = draft }
    }

    var canUndo: Bool {
        canEdit && !hasDraft && (document.map { $0.revision > ($0.historyMetadata?.earliestUndoableRevision ?? 0) } ?? false)
    }

    func undo() async {
        guard canUndo, let row, let doc = document else { return }
        let token = generation
        isSaving = true; errorMessage = nil
        do {
            let intent = try ScarecrowRecordingIntent.undo(revision: doc.revision, source: doc.sourceSHA256)
            let receipt = try await undoOperation(row.canonicalDirectoryName, doc.revision, doc.sourceSHA256)
            guard receipt.requestDigest == intent else { throw ScarecrowBridgeClientError.invalidFrame }
            let loaded = try await load(row.canonicalDirectoryName)
            guard token == generation else { return }
            guard loaded.sessionID == row.canonicalDirectoryName, loaded.revision >= receipt.revision,
                  loaded.sourceSHA256 == receipt.sourceSHA256,
                  loaded.receipts.contains(where: { $0.mutationID == receipt.mutationID && $0.ok && $0.requestDigest == intent })
            else { throw ScarecrowBridgeClientError.invalidFrame }
            document = loaded
        } catch {
            guard token == generation else { return }
            errorMessage = "Undo outcome needs reconciliation. Reload before another change. \(error.localizedDescription)"
            // Disable further writes until an explicit document reread.
            document = nil
        }
        if token == generation { isSaving = false }
    }

    func exportText(to url: URL) throws {
        guard canExport, let document else { throw ScarecrowBridgeClientError.unavailable("Verified corrections are unavailable") }
        try document.correctedText.write(to: url, atomically: true, encoding: .utf8)
    }
}
