import Foundation
import SwiftUI

/// Archive state is independent of Capture and keeps failed drafts per library address.
@MainActor
final class ScarecrowRecordingDetailViewModel: ObservableObject {
    typealias Load = (String) async throws -> ScarecrowRecordingDocument
    typealias Edit = (String, String, Int, String, [ScarecrowRecordingEntryEdit]) async throws -> ScarecrowRecordingMutationReceipt
    typealias Undo = (String, Int, String) async throws -> ScarecrowRecordingMutationReceipt
    typealias SummaryList = (String, Int, String) async throws -> ScarecrowSummaryVersionList
    typealias SummaryRead = (ScarecrowSummaryVersionList, String) async throws -> ScarecrowSummaryVersionPreview
    typealias SummarySelect = (String, String, Int, String) async throws -> ScarecrowRecordingMutationReceipt
    typealias SummaryRequests = (ScarecrowSummaryVersionList, String) async throws -> ScarecrowSummaryRequestInspection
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
    private struct PendingSummarySelection {
        let mutationID: String
        let versionID: String
        let baseRevision: Int
        let sourceSHA256: String
        let requestDigest: String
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
    @Published private(set) var summaryVersionList: ScarecrowSummaryVersionList?
    @Published private(set) var summaryPreview: ScarecrowSummaryVersionPreview?
    @Published private(set) var summaryRequestInspection: ScarecrowSummaryRequestInspection?
    @Published private(set) var isLoadingSummaryRequests = false
    @Published private(set) var isLoadingSummaryVersions = false
    @Published private(set) var isLoadingSummaryPreview = false
    @Published private(set) var isSelectingSummaryVersion = false
    @Published private(set) var summaryVersionError: String?
    private var drafts: [String: Draft] = [:]
    private var pendingSummarySelections: [String: PendingSummarySelection] = [:]
    private static let definiteRejectionCodes: Set<String> = [
        "stale", "invalid_state", "document_validation", "document_capacity", "invalid_command"
    ]
    private var generation = 0
    private var summaryActionGeneration = 0
    private var summaryActionTask: Task<Void, Never>?
    private var summarySelectionNeedsReload = false
    private var summaryLoader: ((ScarecrowMacRecordingRow) async throws -> String?)?
    private var namespace = "synthetic"
    private var load: Load
    private var edit: Edit
    private var undoOperation: Undo
    private var summaryListOperation: SummaryList?
    private var summaryReadOperation: SummaryRead?
    private var summarySelectOperation: SummarySelect?
    private var summaryRequestsOperation: SummaryRequests?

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
        summaryListOperation = { try await client.listSummaryVersions(sessionID: $0,
            expectedRevision: $1, expectedInputDigest: $2) }
        summaryReadOperation = { try await client.readSummaryVersion(from: $0, versionID: $1) }
        summarySelectOperation = { try await client.selectSummaryVersion(sessionID: $0,
            versionID: $1, expectedRevision: $2, mutationID: $3) }
        summaryRequestsOperation = { try await client.inspectSummaryRequests(from: $0, versionID: $1) }
    }

    init(load: @escaping Load, edit: @escaping Edit, undo: @escaping Undo,
         summaryList: SummaryList? = nil, summaryRead: SummaryRead? = nil,
         summarySelect: SummarySelect? = nil, summaryRequests: SummaryRequests? = nil) {
        self.load = load; self.edit = edit; undoOperation = undo
        summaryListOperation = summaryList; summaryReadOperation = summaryRead
        summarySelectOperation = summarySelect; summaryRequestsOperation = summaryRequests
    }

    var canEdit: Bool {
        guard let row, let document else { return false }
        return row.processingState == .complete && !document.isReadOnly && !document.hasConflict
            && document.correctionStateAvailable && document.historyComplete
            && !document.sourceSHA256.isEmpty && !isLoading && !isSaving
            && draft.mutationID == nil && !isSelectingSummaryVersion && !hasPendingSummarySelection
            && !summarySelectionNeedsReload
    }
    var hasDraft: Bool { !draft.texts.isEmpty || !draft.note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || draft.mutationID != nil }
    var canExport: Bool {
        document != nil && document?.hasConflict == false && document?.correctionStateAvailable == true
            && document?.historyComplete == true && !isLoading && !isSaving && draft.mutationID == nil
            && !isSelectingSummaryVersion && !hasPendingSummarySelection && !summarySelectionNeedsReload
    }
    var canRetrySave: Bool {
        row?.processingState == .complete && draft.mutationID != nil && !draft.pendingEdits.isEmpty
            && (document.map { !$0.isReadOnly && $0.correctionStateAvailable && $0.historyComplete } ?? true)
            && draft.baseRevision != nil && draft.baseSHA != nil && !draft.retryRejected && !isLoading && !isSaving
            && !isSelectingSummaryVersion && !hasPendingSummarySelection && !summarySelectionNeedsReload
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
    private func summaryIntentKey(_ address: String) -> String { namespace + "/" + address }

    func reconfigure(client: ScarecrowRecordingDocumentClient) {
        if let row { drafts[draftKey(row.canonicalDirectoryName)] = draft }
        cancelSummaryRequests()
        generation += 1
        nonundoableExplanation = nil; acknowledgesNonundoable = false
        row = nil; document = nil; sourceSummary = nil; draft = Draft(); errorMessage = nil; isLoading = false; isSaving = false
        summaryVersionList = nil; summaryPreview = nil; summaryVersionError = nil
        summaryRequestInspection = nil; isLoadingSummaryRequests = false
        summarySelectionNeedsReload = false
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
        summaryListOperation = { try await client.listSummaryVersions(sessionID: $0,
            expectedRevision: $1, expectedInputDigest: $2) }
        summaryReadOperation = { try await client.readSummaryVersion(from: $0, versionID: $1) }
        summarySelectOperation = { try await client.selectSummaryVersion(sessionID: $0,
            versionID: $1, expectedRevision: $2, mutationID: $3) }
        summaryRequestsOperation = { try await client.inspectSummaryRequests(from: $0, versionID: $1) }
    }

    func updateRow(_ row: ScarecrowMacRecordingRow) {
        guard self.row?.canonicalDirectoryName == row.canonicalDirectoryName else { return }
        self.row = row
    }

    func select(_ row: ScarecrowMacRecordingRow?) async {
        if let old = self.row { drafts[draftKey(old.canonicalDirectoryName)] = draft }
        cancelSummaryRequests()
        generation += 1
        nonundoableExplanation = nil; acknowledgesNonundoable = false
        let token = generation
        self.row = row; document = nil; sourceSummary = nil; errorMessage = nil; isSaving = false
        summaryVersionList = nil; summaryPreview = nil; summaryVersionError = nil
        summaryRequestInspection = nil; isLoadingSummaryRequests = false
        summarySelectionNeedsReload = false
        draft = row.flatMap { drafts[draftKey($0.canonicalDirectoryName)] } ?? Draft()
        guard let row else { isLoading = false; return }
        isLoading = true
        do {
            let loaded = try await load(row.canonicalDirectoryName)
            guard generation == token else { return }
            guard loaded.sessionID == row.canonicalDirectoryName else { throw ScarecrowBridgeClientError.invalidFrame }
            document = loaded
            reconcileDraft(loaded)
            reconcilePendingSummarySelection(address: row.canonicalDirectoryName, document: loaded)
            if summaryListOperation != nil, loaded.inputDigest != nil {
                await reloadSummaryVersions()
            }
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

    var summaryVersions: [ScarecrowSummaryVersion] { summaryVersionList?.versions ?? [] }
    var needsSummarySelectionReload: Bool { summarySelectionNeedsReload }
    var hasPendingSummarySelection: Bool {
        row.map { pendingSummarySelections[summaryIntentKey($0.canonicalDirectoryName)] != nil } ?? false
    }

    func canSelectSummaryVersion(_ versionID: String) -> Bool {
        guard let row, let document, let list = summaryVersionList,
              let version = list.versions.first(where: { $0.versionID == versionID }) else { return false }
        return row.processingState == .complete && list.recordingID == row.canonicalDirectoryName
            && list.revision == document.revision && list.inputDigest == document.inputDigest
            && list.selectedVersionID == document.selectedSummaryVersionID
            && !version.selected && !version.stale && version.inputDigest == document.inputDigest
            && !document.isReadOnly && !document.hasConflict
            && document.correctionStateAvailable && document.historyComplete
            && !isLoading && !isSaving && !isLoadingSummaryVersions && !isLoadingSummaryPreview
            && !isSelectingSummaryVersion && !summarySelectionNeedsReload && !hasDraft
            && draft.mutationID == nil && summarySelectOperation != nil && !hasPendingSummarySelection
    }

    func canRetrySummarySelection(_ versionID: String) -> Bool {
        guard let row, let document, let list = summaryVersionList,
              let pending = pendingSummarySelections[summaryIntentKey(row.canonicalDirectoryName)],
              pending.versionID == versionID,
              let version = list.versions.first(where: { $0.versionID == versionID }),
              list.recordingID == row.canonicalDirectoryName,
              list.revision == document.revision, list.inputDigest == document.inputDigest,
              list.selectedVersionID == document.selectedSummaryVersionID else { return false }
        return row.processingState == .complete && pending.baseRevision == document.revision
            && pending.sourceSHA256 == document.sourceSHA256
            && !version.stale && version.inputDigest == document.inputDigest
            && document.selectedSummaryVersionID != versionID
            && !document.isReadOnly && !document.hasConflict && document.correctionStateAvailable
            && document.historyComplete && !isLoading && !isSaving && !isLoadingSummaryVersions
            && !isLoadingSummaryPreview && !isSelectingSummaryVersion && !summarySelectionNeedsReload
            && !hasDraft && draft.mutationID == nil && summarySelectOperation != nil
    }

    func reloadSummaryVersions() async {
        guard let row, let document, let inputDigest = document.inputDigest,
              let operation = summaryListOperation else { return }
        summaryActionTask?.cancel()
        summaryActionGeneration += 1
        let actionToken = summaryActionGeneration, selectionToken = generation
        let address = row.canonicalDirectoryName, revision = document.revision
        summaryVersionList = nil
        if summaryPreview?.inputDigest != inputDigest { summaryPreview = nil }
        isLoadingSummaryPreview = false
        isLoadingSummaryVersions = true
        if !summarySelectionNeedsReload { summaryVersionError = nil }
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            await self.loadSummaryVersions(address: address, revision: revision,
                inputDigest: inputDigest, selectionToken: selectionToken, actionToken: actionToken,
                operation: operation)
        }
        summaryActionTask = task
        await task.value
        if summaryActionGeneration == actionToken { summaryActionTask = nil }
    }

    /// Loads exact stored requests for a retained version, including old ones.
    /// Ignored if the recording or list changed while the pages were in flight.
    func inspectSummaryRequests(_ versionID: String) async {
        guard let list = summaryVersionList, !isLoadingSummaryRequests,
              list.versions.contains(where: { $0.versionID == versionID }),
              let operation = summaryRequestsOperation else { return }
        let token = generation
        isLoadingSummaryRequests = true; summaryVersionError = nil
        defer { if generation == token { isLoadingSummaryRequests = false } }
        do {
            let inspection = try await operation(list, versionID)
            guard generation == token, summaryVersionList == list else { return }
            summaryRequestInspection = inspection
        } catch {
            guard generation == token else { return }
            summaryRequestInspection = nil
            summaryVersionError = "Exact requests could not be verified. \(error.localizedDescription)"
        }
    }

    func previewSummaryVersion(_ versionID: String) async {
        guard let list = summaryVersionList, !isLoadingSummaryVersions,
              !isSelectingSummaryVersion, !isLoadingSummaryPreview, !summarySelectionNeedsReload,
              let version = list.versions.first(where: { $0.versionID == versionID }),
              let operation = summaryReadOperation else { return }
        summaryActionTask?.cancel()
        summaryActionGeneration += 1
        let actionToken = summaryActionGeneration, selectionToken = generation
        isLoadingSummaryPreview = true; summaryVersionError = nil
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            await self.loadSummaryPreview(list: list, version: version,
                selectionToken: selectionToken, actionToken: actionToken, operation: operation)
        }
        summaryActionTask = task
        await task.value
        if summaryActionGeneration == actionToken { summaryActionTask = nil }
    }

    func selectSummaryVersion(_ versionID: String) async {
        guard let row, let document,
              let list = summaryVersionList,
              let version = list.versions.first(where: { $0.versionID == versionID }) else { return }
        let intentKey = summaryIntentKey(row.canonicalDirectoryName)
        let pending: PendingSummarySelection
        if let existing = pendingSummarySelections[intentKey] {
            guard canRetrySummarySelection(versionID) else { return }
            pending = existing
        } else {
            guard canSelectSummaryVersion(versionID) else { return }
            let mutationID = UUID().uuidString
            let requestDigest: String
            do {
                requestDigest = try ScarecrowRecordingIntent.digest([
                    "action": "select_summary", "version_id": versionID,
                    "recording_id": row.canonicalDirectoryName,
                ])
            } catch {
                summaryVersionError = "Summary selection intent could not be prepared. No change was sent."
                return
            }
            pending = .init(mutationID: mutationID, versionID: versionID,
                            baseRevision: document.revision, sourceSHA256: document.sourceSHA256,
                            requestDigest: requestDigest)
            pendingSummarySelections[intentKey] = pending
        }
        summaryActionTask?.cancel()
        summaryActionGeneration += 1
        let actionToken = summaryActionGeneration, selectionToken = generation
        let address = row.canonicalDirectoryName, before = document
        isSelectingSummaryVersion = true; summaryVersionError = nil
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            await self.selectSummaryVersion(version, from: list, address: address,
                before: before, pending: pending,
                selectionToken: selectionToken, actionToken: actionToken)
        }
        summaryActionTask = task
        await task.value
        if summaryActionGeneration == actionToken { summaryActionTask = nil }
    }

    private func loadSummaryVersions(address: String, revision: Int, inputDigest: String,
                                    selectionToken: Int, actionToken: Int,
                                    operation: SummaryList) async {
        do {
            let list = try await operation(address, revision, inputDigest)
            try Task.checkCancellation()
            guard generation == selectionToken, row?.canonicalDirectoryName == address,
                  summaryActionGeneration == actionToken else { return }
            guard document?.revision == revision, document?.inputDigest == inputDigest,
                  list.recordingID == address, list.revision == revision,
                  list.inputDigest == inputDigest,
                  list.selectedVersionID == document?.selectedSummaryVersionID else {
                isLoadingSummaryVersions = false
                if !summarySelectionNeedsReload {
                    summaryVersionError = "Summary versions no longer match this recording. Reload the recording and retry."
                }
                return
            }
            summaryVersionList = list
            if !summarySelectionNeedsReload { summaryVersionError = nil }
        } catch {
            guard !Task.isCancelled, generation == selectionToken else { return }
            if !summarySelectionNeedsReload {
                summaryVersionError = "Summary versions could not be loaded. Retry to try again. \(error.localizedDescription)"
            }
        }
        if generation == selectionToken, summaryActionGeneration == actionToken {
            isLoadingSummaryVersions = false
        }
    }

    private func loadSummaryPreview(list: ScarecrowSummaryVersionList,
                                    version: ScarecrowSummaryVersion,
                                    selectionToken: Int, actionToken: Int,
                                    operation: SummaryRead) async {
        do {
            let preview = try await operation(list, version.versionID)
            try Task.checkCancellation()
            guard generation == selectionToken, row?.canonicalDirectoryName == list.recordingID,
                  summaryActionGeneration == actionToken else { return }
            guard
                  document?.revision == list.revision, document?.inputDigest == list.inputDigest,
                  preview.recordingID == list.recordingID, preview.revision == list.revision,
                  preview.inputDigest == list.inputDigest, preview.version == version else {
                isLoadingSummaryPreview = false
                summaryVersionError = "Summary preview no longer matches this recording. Reload before retrying Preview."
                return
            }
            summaryPreview = preview
            summaryVersionError = nil
        } catch {
            guard !Task.isCancelled, generation == selectionToken else { return }
            summaryVersionError = "Summary preview could not be verified. Retry Preview to try again. \(error.localizedDescription)"
        }
        if generation == selectionToken, summaryActionGeneration == actionToken {
            isLoadingSummaryPreview = false
        }
    }

    private func selectSummaryVersion(_ version: ScarecrowSummaryVersion,
                                      from list: ScarecrowSummaryVersionList,
                                      address: String, before: ScarecrowRecordingDocument,
                                      pending: PendingSummarySelection,
                                      selectionToken: Int, actionToken: Int) async {
        guard let operation = summarySelectOperation else {
            finishSummarySelection(actionToken: actionToken,
                error: "Summary selection is unavailable. Reload before selecting again.", needsReload: true)
            return
        }
        guard pending.versionID == version.versionID, pending.baseRevision == before.revision,
              pending.sourceSHA256 == before.sourceSHA256 else {
            finishSummarySelection(actionToken: actionToken,
                error: "The retained selection intent no longer matches this recording. Reload before continuing.",
                needsReload: true)
            return
        }
        do {
            let receipt = try await operation(address, version.versionID, before.revision, pending.mutationID)
            try Task.checkCancellation()
            guard receipt.ok, receipt.mutationID == pending.mutationID, receipt.sessionID == address,
                  receipt.revision > before.revision, receipt.sourceSHA256 == before.sourceSHA256,
                  receipt.action == "select_summary", receipt.requestDigest == pending.requestDigest else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            let loaded = try await load(address)
            try Task.checkCancellation()
            guard generation == selectionToken, row?.canonicalDirectoryName == address,
                  loaded.sessionID == address, loaded.revision >= receipt.revision,
                  loaded.sourceSHA256 == receipt.sourceSHA256,
                  loaded.selectedSummaryVersionID == version.versionID,
                  loaded.receipts.contains(where: {
                      $0.ok && $0.mutationID == pending.mutationID
                          && $0.requestDigest == pending.requestDigest && $0.action == "select_summary"
                          && $0.revision == receipt.revision && $0.sessionID == address
                          && $0.sourceSHA256 == receipt.sourceSHA256
                  }) else { throw ScarecrowBridgeClientError.invalidFrame }
            pendingSummarySelections.removeValue(forKey: summaryIntentKey(address))
            document = loaded
            summarySelectionNeedsReload = false
            summaryPreview = summaryPreview?.version.versionID == version.versionID ? summaryPreview : nil
            summaryVersionList = nil
            isSelectingSummaryVersion = false
            await reloadSummaryVersions()
        } catch {
            guard !Task.isCancelled, generation == selectionToken else { return }
            if let bridgeError = error as? ScarecrowBridgeClientError,
               case .commandFailed(_, let code) = bridgeError,
               let code, Self.definiteRejectionCodes.contains(code) {
                pendingSummarySelections.removeValue(forKey: summaryIntentKey(address))
            }
            summarySelectionNeedsReload = true
            summaryVersionError = "Selection could not be confirmed. Reload the recording before selecting another version. \(error.localizedDescription)"
            isSelectingSummaryVersion = false
        }
        if generation == selectionToken, summaryActionGeneration == actionToken {
            isSelectingSummaryVersion = false
        }
    }

    private func reconcilePendingSummarySelection(address: String,
                                                   document: ScarecrowRecordingDocument) {
        guard let pending = pendingSummarySelections[summaryIntentKey(address)] else {
            summarySelectionNeedsReload = false
            return
        }
        if let receipt = document.receipts.first(where: { $0.mutationID == pending.mutationID }) {
            guard receipt.ok, receipt.requestDigest == pending.requestDigest,
                  receipt.action == "select_summary", receipt.sessionID == address,
                  receipt.sourceSHA256 == pending.sourceSHA256,
                  receipt.revision > pending.baseRevision,
                  receipt.revision <= document.revision else {
                summarySelectionNeedsReload = true
                summaryVersionError = "The retained summary selection does not match its saved receipt. No new selection will be sent."
                return
            }
            pendingSummarySelections.removeValue(forKey: summaryIntentKey(address))
            summarySelectionNeedsReload = false
            summaryVersionError = document.selectedSummaryVersionID == pending.versionID ? nil
                : "The selection receipt is saved, but another version is now selected."
        } else if document.revision == pending.baseRevision
                    && document.sourceSHA256 == pending.sourceSHA256 {
            summarySelectionNeedsReload = false
            summaryVersionError = "The prior selection has no saved receipt. Retry to resend the same selection request."
        } else {
            summarySelectionNeedsReload = true
            summaryVersionError = "A prior selection outcome remains unresolved. No new selection will be sent."
        }
    }

    private func finishSummarySelection(actionToken: Int, error: String, needsReload: Bool) {
        guard summaryActionGeneration == actionToken else { return }
        summarySelectionNeedsReload = needsReload
        isSelectingSummaryVersion = false; summaryVersionError = error
    }

    private func cancelSummaryRequests() {
        summaryActionGeneration += 1
        summaryActionTask?.cancel(); summaryActionTask = nil
        isLoadingSummaryVersions = false; isLoadingSummaryPreview = false
        isSelectingSummaryVersion = false
    }

    func discardPendingSummarySelection() {
        guard let row, hasPendingSummarySelection, summarySelectionNeedsReload,
              !isLoading, !isSaving, !isSelectingSummaryVersion else { return }
        cancelSummaryRequests()
        pendingSummarySelections.removeValue(forKey: summaryIntentKey(row.canonicalDirectoryName))
        summaryVersionList = nil
        summaryPreview = nil
        summarySelectionNeedsReload = true
        summaryVersionError = "Pending selection retry discarded locally. Reload to verify the saved selection before editing or exporting."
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
            await reloadSummaryVersions()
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
            await reloadSummaryVersions()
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
