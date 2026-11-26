import Combine
import Foundation
import SwiftUI

/// Archive state is independent of Capture and keeps failed drafts per library address.
@MainActor
final class ScarecrowRecordingDetailViewModel: ObservableObject {
    typealias Load = (String) async throws -> ScarecrowRecordingDocument
    typealias Edit = (String, String, Int, String, [ScarecrowRecordingEntryEdit]) async throws -> ScarecrowRecordingMutationReceipt
    typealias SpeakerSplit = (String, String, Int, String, [ScarecrowRecordingSpeakerSplitItem]) async throws -> ScarecrowRecordingMutationReceipt
    typealias Undo = (String, Int, String) async throws -> ScarecrowRecordingMutationReceipt
    typealias SummaryList = (String, Int, String) async throws -> ScarecrowSummaryVersionList
    typealias SummaryRead = (ScarecrowSummaryVersionList, String) async throws -> ScarecrowSummaryVersionPreview
    typealias SummarySelect = (String, String, Int, String, String) async throws -> ScarecrowRecordingMutationReceipt
    typealias SummaryRequests = (ScarecrowSummaryVersionList, String) async throws -> ScarecrowSummaryRequestInspection
    enum BulkSpeakerSourceFilter: String, CaseIterable, Identifiable {
        case all
        case mic
        case system

        var id: String { rawValue }
        var title: String {
            switch self {
            case .all: "All"
            case .mic: "Mic"
            case .system: "System"
            }
        }

        func includes(source: String?) -> Bool {
            switch self {
            case .all: true
            case .mic: source == "mic"
            case .system: source == "sys"
            }
        }
    }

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
        var speakerSplits: [String: ScarecrowRecordingSpeakerSplitDraft] = [:]
    }
    private struct PendingSummarySelection {
        let mutationID: String
        let versionID: String
        let baseRevision: Int
        let sourceSHA256: String
        let requestDigest: String
    }
    @Published var nonundoableExplanation: String?
    var acknowledgedEdit: Edit?; var acknowledgesNonundoable = false
    // Width state reserved for the adaptive detail layout.
    @Published var isSideBySide = false
    @Published var selectedTab = "Transcript"
    @Published var row: ScarecrowMacRecordingRow?
    @Published var transcriptCopyStatusMessage: String?
    @Published var document: ScarecrowRecordingDocument? {
        didSet {
            if oldValue?.sessionID != document?.sessionID || oldValue?.revision != document?.revision
                || oldValue?.sourceSHA256 != document?.sourceSHA256 || oldValue?.inputDigest != document?.inputDigest
                || oldValue?.projectionDigest != document?.projectionDigest {
                transcriptCopyStatusMessage = nil
                richTranscript.invalidate()
                exportModel?.navigationChanged()
                reportModel?.navigationChanged()
            }
        }
    }
    let references = ScarecrowEnrichmentModel()
    let richTranscript = ScarecrowRecordingRichTranscriptModel()
    var richRelay: AnyCancellable?
    @Published private(set) var exportModel: ScarecrowRecordingExportViewModel?
    @Published private(set) var reportModel: ScarecrowRecordingReportViewModel?
    @Published private(set) var sourceSummary: String?
    @Published var isLoading = false
    @Published var isSaving = false
    @Published var errorMessage: String?
    @Published var draft = Draft()
    @Published private(set) var summaryVersionList: ScarecrowSummaryVersionList?
    @Published private(set) var summaryPreview: ScarecrowSummaryVersionPreview?
    @Published private(set) var summaryRequestInspection: ScarecrowSummaryRequestInspection?
    let summaryRegeneration = ScarecrowSummaryRegenerationCoordinator()
    @Published private(set) var isLoadingSummaryRequests = false
    @Published private(set) var isLoadingSummaryVersions = false
    @Published private(set) var isLoadingSummaryPreview = false
    @Published private(set) var isSelectingSummaryVersion = false
    @Published private(set) var summaryVersionError: String?
    var drafts: [String: Draft] = [:]
    @Published var inlineDraft: InlineDraft?
    @Published var inlineStatus: String?
    var inlineDrafts: [String: InlineDraft] = [:]
    var inlineSequences: [String: Int] = [:]
    var inlineDebounce: Task<Void, Never>?
    let inlineIdle = ScarecrowInlineIdleSeal()
    var inlineOperation: InlineOperation?
    var pendingInlineTarget: (kind: String, text: String, entry: ScarecrowRecordingEntry?, entryID: String?)?
    private var pendingSummarySelections: [String: PendingSummarySelection] = [:]
    static let definiteRejectionCodes: Set<String> = [
        ScarecrowRecorderErrorCode.stale.rawValue,
        ScarecrowRecorderErrorCode.invalidState.rawValue,
        ScarecrowRecorderErrorCode.documentValidation.rawValue,
        ScarecrowRecorderErrorCode.documentCapacity.rawValue,
        ScarecrowRecorderErrorCode.invalidCommand.rawValue,
        ScarecrowRecorderErrorCode.nonundoableAcknowledgementRequired.rawValue,
    ]
    var generation = 0
    private var summaryActionGeneration = 0
    private var summaryActionTask: Task<Void, Never>?
    private var summarySelectionNeedsReload = false
    private var summaryLoader: ((ScarecrowMacRecordingRow) async throws -> String?)?
    var namespace = "synthetic"
    var load: Load
    var edit: Edit
    public typealias BulkSpeakerPreview = (String, Int?, String?, String?, String?, Int, Int) async throws -> [String: Any]
    public typealias BulkSpeakerAssign = (String, String, [[String: String]], Int, String, String, String) async throws -> ScarecrowRecordingMutationReceipt
    var speakerSplitOperation: SpeakerSplit?
    var bulkSpeakerPreviewOperation: BulkSpeakerPreview?
    var bulkSpeakerAssignOperation: BulkSpeakerAssign?
    var undoOperation: Undo
    @Published public var bulkSpeakerPreviewEntries: [[String: Any]] = []
    @Published public var bulkSpeakerSourceFilter: BulkSpeakerSourceFilter = .all
    @Published public var bulkSpeakerSelectedEntryIDs: Set<String> = []
    @Published public var bulkSpeakerPreviewCursor = 0
    @Published public var bulkSpeakerPreviewNextCursor: Int?
    @Published public var bulkSpeakerPreviewTotalCount = 0
    @Published public var bulkSpeakerIneligibleIdentityCount = 0
    var bulkSpeakerSelectedSourceDigests: [String: String] = [:]
    var bulkSpeakerBaseRevision: Int?
    var bulkSpeakerBaseSourceSHA256: String?
    var bulkSpeakerRequestedSpeaker: String?

    nonisolated static let maxBulkSpeakerSelectionBytes = 60_000

    public var bulkSpeakerVisiblePreviewEntries: [[String: Any]] {
        bulkSpeakerPreviewEntries.filter {
            bulkSpeakerSourceFilter.includes(source: $0["source"] as? String)
        }
    }

    public var bulkSpeakerPreviewRangeLabel: String {
        guard !bulkSpeakerPreviewEntries.isEmpty else { return "No matching utterances" }
        let first = bulkSpeakerPreviewCursor + 1
        let last = bulkSpeakerPreviewCursor + bulkSpeakerPreviewEntries.count
        return "Showing \(first)-\(last) of \(bulkSpeakerPreviewTotalCount)"
    }

    func bulkSpeakerSelectionItems(
        for ids: Set<String>,
        sourceDigests: [String: String]? = nil
    ) -> [[String: String]]? {
        let digests = sourceDigests ?? bulkSpeakerSelectedSourceDigests
        var items: [[String: String]] = []
        for entryID in ids.sorted() {
            guard let digest = digests[entryID], digest.utf8.count == 64 else { return nil }
            items.append(["entry_id": entryID, "expected_digest": digest])
        }
        return items
    }

    public func setBulkSpeakerEntry(
        id entryID: String,
        sourceDigest: String,
        selected: Bool
    ) {
        var candidateIDs = bulkSpeakerSelectedEntryIDs
        var candidateDigests = bulkSpeakerSelectedSourceDigests
        if selected {
            guard !entryID.isEmpty, sourceDigest.utf8.count == 64 else {
                errorMessage = "This utterance lacks a stable source identity and cannot be selected."
                return
            }
            candidateIDs.insert(entryID)
            candidateDigests[entryID] = sourceDigest
            guard bulkSpeakerSelectionSize(candidateIDs, sourceDigests: candidateDigests)
                    <= Self.maxBulkSpeakerSelectionBytes else {
                errorMessage = "These lines exceed the safe request size. Select fewer lines."
                return
            }
        } else {
            candidateIDs.remove(entryID)
            candidateDigests.removeValue(forKey: entryID)
        }
        bulkSpeakerSelectedEntryIDs = candidateIDs
        bulkSpeakerSelectedSourceDigests = candidateDigests
        errorMessage = nil
    }

    public func selectAllVisibleBulkSpeakerEntries() {
        var candidateIDs = bulkSpeakerSelectedEntryIDs
        var candidateDigests = bulkSpeakerSelectedSourceDigests
        for entry in bulkSpeakerVisiblePreviewEntries {
            guard let entryID = entry["entry_id"] as? String,
                  !entryID.isEmpty,
                  let digest = entry["source_digest"] as? String,
                  digest.utf8.count == 64 else {
                errorMessage = "A visible utterance lacks a stable source identity."
                return
            }
            candidateIDs.insert(entryID)
            candidateDigests[entryID] = digest
        }
        guard bulkSpeakerSelectionSize(candidateIDs, sourceDigests: candidateDigests)
                <= Self.maxBulkSpeakerSelectionBytes else {
            errorMessage = "These lines exceed the safe request size. Select fewer lines."
            return
        }
        bulkSpeakerSelectedEntryIDs = candidateIDs
        bulkSpeakerSelectedSourceDigests = candidateDigests
        errorMessage = nil
    }

    func bulkSpeakerSelectionSize(
        _ ids: Set<String>,
        sourceDigests: [String: String]? = nil
    ) -> Int {
        guard let items = bulkSpeakerSelectionItems(for: ids, sourceDigests: sourceDigests),
              let data = try? JSONSerialization.data(withJSONObject: items) else {
            return Self.maxBulkSpeakerSelectionBytes + 1
        }
        return data.count
    }

    public func deselectVisibleBulkSpeakerEntries() {
        var candidateIDs = bulkSpeakerSelectedEntryIDs
        var candidateDigests = bulkSpeakerSelectedSourceDigests
        for entry in bulkSpeakerVisiblePreviewEntries {
            guard let entryID = entry["entry_id"] as? String else { continue }
            candidateIDs.remove(entryID)
            candidateDigests.removeValue(forKey: entryID)
        }
        bulkSpeakerSelectedEntryIDs = candidateIDs
        bulkSpeakerSelectedSourceDigests = candidateDigests
        errorMessage = nil
    }
    @Published public var bulkSpeakerBoundProjectionDigest: String? = nil
    @Published public var bulkSpeakerTargetName: String = ""
    @Published public var isBulkSpeakerActive: Bool = false
    private var summaryListOperation: SummaryList?
    private var summaryReadOperation: SummaryRead?
    private var summarySelectOperation: SummarySelect?
    private var summaryRequestsOperation: SummaryRequests?

    init(client: ScarecrowRecordingDocumentClient) {
        exportModel = ScarecrowRecordingExportViewModel(client: client)
        reportModel = ScarecrowRecordingReportViewModel(client: client)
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
        speakerSplitOperation = { try await client.applySpeakerSplits(sessionID: $0, mutationID: $1,
            expectedRevision: $2, expectedSourceSHA256: $3, items: $4) }
        bulkSpeakerPreviewOperation = { try await client.previewBulkSpeakerAssignment(sessionID: $0,
            expectedRevision: $1, expectedSourceSHA256: $2, expectedProjectionDigest: $3, speaker: $4, cursor: $5, pageSize: $6) }
        bulkSpeakerAssignOperation = { try await client.bulkAssignSpeakers(sessionID: $0, name: $1,
            items: $2, expectedRevision: $3, expectedSourceSHA256: $4, expectedProjectionDigest: $5, mutationID: $6) }
        undoOperation = { try await client.undo(sessionID: $0, expectedRevision: $1,
            expectedSourceSHA256: $2) }
        summaryListOperation = { try await client.listSummaryVersions(sessionID: $0,
            expectedRevision: $1, expectedInputDigest: $2) }
        summaryReadOperation = { try await client.readSummaryVersion(from: $0, versionID: $1) }
        summarySelectOperation = { try await client.selectSummaryVersion(sessionID: $0,
            versionID: $1, expectedRevision: $2, expectedSourceSHA256: $3, mutationID: $4) }
        summaryRequestsOperation = { try await client.inspectSummaryRequests(from: $0, versionID: $1) }
        configureInline(client: client)
        configureEnrichment(client: client)
        configureRichTranscript(client: client)
        summaryRegeneration.configure(client: client, namespace: namespace)
    }

    init(load: @escaping Load, edit: @escaping Edit, undo: @escaping Undo,
         summaryList: SummaryList? = nil, summaryRead: SummaryRead? = nil,
         summarySelect: SummarySelect? = nil, summaryRequests: SummaryRequests? = nil,
         inlineOperation: InlineOperation? = nil, speakerSplit: SpeakerSplit? = nil,
         bulkSpeakerPreview: BulkSpeakerPreview? = nil, bulkSpeakerAssign: BulkSpeakerAssign? = nil) {
        self.load = load; self.edit = edit; undoOperation = undo
        speakerSplitOperation = speakerSplit
        bulkSpeakerPreviewOperation = bulkSpeakerPreview
        bulkSpeakerAssignOperation = bulkSpeakerAssign
        self.inlineOperation = inlineOperation
        summaryListOperation = summaryList; summaryReadOperation = summaryRead
        summarySelectOperation = summarySelect; summaryRequestsOperation = summaryRequests
    }

    var canEdit: Bool {
        guard let row, let document else { return false }
        return row.processingState == .complete && !document.isReadOnly && !document.hasConflict
            && document.correctionStateAvailable && document.historyComplete
            && !document.sourceSHA256.isEmpty && !isLoading && !isSaving
            && draft.mutationID == nil && !isSelectingSummaryVersion && !hasPendingSummarySelection
            && !summarySelectionNeedsReload && inlineDraft == nil && draft.speakerSplits.isEmpty
    }
    var hasDraft: Bool { inlineDraft != nil || !draft.texts.isEmpty || !draft.note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || draft.mutationID != nil || !draft.speakerSplits.isEmpty }
    var canExport: Bool {
        document != nil && document?.hasConflict == false && document?.correctionStateAvailable == true
            && document?.historyComplete == true && !isLoading && !isSaving && draft.mutationID == nil
            && !isSelectingSummaryVersion && !hasPendingSummarySelection && !summarySelectionNeedsReload && inlineDraft == nil
            && draft.speakerSplits.isEmpty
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

    func draftKey(_ address: String) -> String { namespace + "/" + address }
    private func summaryIntentKey(_ address: String) -> String { namespace + "/" + address }

    func reconfigure(client: ScarecrowRecordingDocumentClient) {
        suspendInlineEditing(); inlineDraft = nil; inlineStatus = nil
        if let row { drafts[draftKey(row.canonicalDirectoryName)] = draft }
        cancelSummaryRequests()
        generation += 1
        nonundoableExplanation = nil; acknowledgesNonundoable = false
        row = nil; document = nil; sourceSummary = nil; draft = Draft(); errorMessage = nil; isLoading = false; isSaving = false
        references.select(address: nil)
        summaryVersionList = nil; summaryPreview = nil; summaryVersionError = nil
        summaryRequestInspection = nil; isLoadingSummaryRequests = false
        summarySelectionNeedsReload = false
        configureInline(client: client)
        configureEnrichment(client: client)
        configureRichTranscript(client: client)
        exportModel?.navigationChanged()
        exportModel = ScarecrowRecordingExportViewModel(client: client)
        reportModel?.navigationChanged()
        reportModel = ScarecrowRecordingReportViewModel(client: client)
        namespace = client.recordingsDirectory.standardizedFileURL.path
        summaryRegeneration.configure(client: client, namespace: namespace)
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
        speakerSplitOperation = { try await client.applySpeakerSplits(sessionID: $0, mutationID: $1,
            expectedRevision: $2, expectedSourceSHA256: $3, items: $4) }
        bulkSpeakerPreviewOperation = { try await client.previewBulkSpeakerAssignment(sessionID: $0,
            expectedRevision: $1, expectedSourceSHA256: $2, expectedProjectionDigest: $3, speaker: $4, cursor: $5, pageSize: $6) }
        bulkSpeakerAssignOperation = { try await client.bulkAssignSpeakers(sessionID: $0, name: $1,
            items: $2, expectedRevision: $3, expectedSourceSHA256: $4, expectedProjectionDigest: $5, mutationID: $6) }
        undoOperation = { try await client.undo(sessionID: $0, expectedRevision: $1, expectedSourceSHA256: $2) }
        summaryListOperation = { try await client.listSummaryVersions(sessionID: $0,
            expectedRevision: $1, expectedInputDigest: $2) }
        summaryReadOperation = { try await client.readSummaryVersion(from: $0, versionID: $1) }
        summarySelectOperation = { try await client.selectSummaryVersion(sessionID: $0,
            versionID: $1, expectedRevision: $2, expectedSourceSHA256: $3, mutationID: $4) }
        summaryRequestsOperation = { try await client.inspectSummaryRequests(from: $0, versionID: $1) }
    }

    func updateRow(_ row: ScarecrowMacRecordingRow) {
        guard self.row?.canonicalDirectoryName == row.canonicalDirectoryName else { return }
        self.row = row
    }

    func select(_ row: ScarecrowMacRecordingRow?) async {
        transcriptCopyStatusMessage = nil
        reportModel?.navigationChanged()
        guard await sealInlineBeforeSelecting(row) else { return }
        if let old = self.row { drafts[draftKey(old.canonicalDirectoryName)] = draft }
        cancelSummaryRequests()
        generation += 1
        nonundoableExplanation = nil; acknowledgesNonundoable = false
        let token = generation
        inlineDraft = row.flatMap { inlineDrafts[draftKey($0.canonicalDirectoryName)] }; inlineStatus = nil
        self.row = row; document = nil; sourceSummary = nil; errorMessage = nil; isSaving = false
        references.select(address: row?.canonicalDirectoryName)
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
            restoreInlineDraft(loaded)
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
            let receipt = try await operation(address, version.versionID, before.revision,
                                              before.sourceSHA256, pending.mutationID)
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

    /// Legacy synchronous callers must first use the canonical export sheet.
    func exportText(to url: URL) throws {
        throw ScarecrowBridgeClientError.unavailable("Prepare a canonical export before saving a copy.")
    }
}
