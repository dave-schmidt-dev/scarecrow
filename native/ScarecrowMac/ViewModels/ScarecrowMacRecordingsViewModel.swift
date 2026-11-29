import AppKit
import AVFAudio
import Combine
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

@MainActor
public final class ScarecrowMacRecordingsViewModel: ObservableObject {
    @Published public private(set) var rows: [ScarecrowMacRecordingRow] = []
    @Published public private(set) var isRefreshing = false
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var metadataSavingSessionID: String?
    @Published public private(set) var metadataSaveError: String?
    @Published public private(set) var recordingsDirectory: URL
    public enum Filter: String, CaseIterable {
        case all = "All"
        case active = "Active"
        case processing = "Processing"
        case ready = "Ready"
        case interrupted = "Interrupted"
        case recovery = "Needs recovery"
    }
    @Published public var filter: Filter = .all {
        didSet { if readingState.filter != filter.rawValue { readingState.filter = filter.rawValue; persistReadingState() } }
    }
    @Published public private(set) var readingState: ScarecrowLibraryReadingState
    @Published public private(set) var readingStateError: String?
    public let playback = ScarecrowRecordingPlayback()
    /// Plays interrupted recordings' original audio from read-only copies.
    public let recoveryPlayer = ScarecrowRecoveryAudioPlayer()
    private var playbackSink: AnyCancellable?
    private var readingStore: ScarecrowLibraryReadingStateStore
    private var readingSaveTask: Task<Void, Never>?
    private var pendingReadingSave: (state: ScarecrowLibraryReadingState, store: ScarecrowLibraryReadingStateStore)?
    public var matchingCount: Int { visibleRows.count }
    public var selectedRecording: String? { readingState.selection }
    /// Stop this recording's audio before its library controls disappear or Trash begins.
    public func stopPlayback(for recordingID: String) {
        if playback.recordingID == recordingID { playback.stop() }
        if recoveryPlayer.recordingID == recordingID { recoveryPlayer.stop() }
    }
    /// Reload the repaired recording's audio while preserving current catalog metadata.
    func applyBridgeEvent(_ event: ScarecrowBridgeEvent) async {
        guard event.name == "recording_audio_repaired", let address = event.recordingAddress,
              !address.isEmpty, rows.contains(where: { $0.canonicalDirectoryName == address }) else { return }
        let root = recordingsDirectory
        let session = root.appendingPathComponent(address, isDirectory: true)
        let inventory = await Task.detached(priority: .utility) {
            ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: root)
        }.value
        guard recordingsDirectory == root,
              let index = rows.firstIndex(where: { $0.canonicalDirectoryName == address }) else { return }
        rows[index].audioInventory = inventory
    }

    public func selectRecording(_ address: String?) {
        guard address != nil || (!isRefreshing && !visibleRows.isEmpty) else { return }
        playback.stop()
        guard address == nil || rows.contains(where: { $0.canonicalDirectoryName == address }) else { return }
        readingState.selection = address; persistReadingState()
    }
    public func setLibraryAnchor(_ address: String?) {
        guard address == nil || rows.contains(where: { $0.canonicalDirectoryName == address }) else { return }
        if readingState.libraryAnchor != address { readingState.libraryAnchor = address; persistReadingState() }
    }
    public func setDetailAnchor(_ anchor: String?, address: String) {
        guard rows.contains(where: { $0.canonicalDirectoryName == address }) else { return }
        readingState.setDetailAnchor(anchor, for: address); persistReadingState()
    }
    public func setDetailTab(_ tab: String, address: String) {
        guard ["Transcript", "Summary"].contains(tab) else { return }
        readingState.detailTabs[address] = tab
        while readingState.detailTabs.count > 128, let key = readingState.detailTabs.keys.filter({ $0 != address }).sorted().first { readingState.detailTabs.removeValue(forKey: key) }
        persistReadingState()
    }
    private func persistReadingState() {
        readingState.revision += 1
        let state = readingState; let store = readingStore
        pendingReadingSave = (state, store)
        readingSaveTask?.cancel()
        readingSaveTask = Task {
            do {
                try await Task.sleep(for: .milliseconds(150))
                try Task.checkCancellation()
                try await Task.detached { try store.save(state) }.value
                if state == readingState, pendingReadingSave?.state == state {
                    pendingReadingSave = nil
                    readingStateError = nil
                }
            } catch is CancellationError { return }
            catch { if state.libraryIdentity == readingState.libraryIdentity, state.revision == readingState.revision { readingStateError = "Library reading position could not be saved." } }
        }
    }
    /// Publish the captured final snapshot before cancellation or leaving this library.
    public func flushReadingState() {
        guard let pending = pendingReadingSave else { return }
        readingSaveTask?.cancel(); readingSaveTask = nil
        pendingReadingSave = nil
        let state = pending.state; let store = pending.store
        Task { [weak self] in
            do { try await Task.detached { try store.save(state) }.value }
            catch {
                if self?.readingState.libraryIdentity == state.libraryIdentity, self?.readingState.revision == state.revision {
                    self?.readingStateError = "Library reading position could not be saved."
                }
            }
        }
    }
    deinit {
        readingSaveTask?.cancel()
        if let pending = pendingReadingSave {
            Task.detached { try? pending.store.save(pending.state) }
        }
    }
    private func retainExistingReadingState() {
        if let id = recoveryPlayer.recordingID, !rows.contains(where: { $0.id == id }) {
            recoveryPlayer.stop()
        }
        let before = readingState
        readingState.retainExisting(Set(rows.map(\.canonicalDirectoryName)))
        if before != readingState { playback.stop(); persistReadingState() }
    }
    @Published public private(set) var query = ""
    private var effectiveQuery: String { query.trimmingCharacters(in: .whitespacesAndNewlines) }
    @Published public private(set) var searchResults: [ScarecrowRecordingSearchResult] = []
    @Published public private(set) var isSearching = false
    @Published public private(set) var searchIncomplete = false
    @Published public private(set) var searchError: String?
    private var searchGeneration = 0
    private var searchTask: Task<Void, Never>?
    private var searchOperation: ((String, String?) async throws -> ScarecrowRecordingSearchPage)?
    private var libraryGeneration = 0
    private var catalog: ScarecrowMacRecordingCatalog
    @Published public private(set) var automaticTitleStatus: String?
    @Published public private(set) var automaticTitleUndo: AutomaticTitleUndo?
    @Published private var automaticTitleTasks: [String: (UUID, Task<Void, Never>)] = [:]
    private var metadataStore: ScarecrowMacRecordingMetadataStore
    @Published public internal(set) var recoveryNoticeDismissal: ScarecrowRecoveryNoticeDismissal
    var recoveryDismissalStore: ScarecrowRecoveryNoticeDismissalStore
    private let defaults: UserDefaults
    private var refreshGeneration = 0
    private var metadataSaveSessionID: String?
    /// A request to open one recording, matched by folder name against the catalog rows.
    public struct OpenRequest: Equatable, Sendable {
        /// The recording's folder name (`canonicalDirectoryName`), never a full path.
        public let address: String
        public let tab: String
        public let reviewTimedOut: Bool
        let token: Int
    }
    /// A request whose folder the catalog now lists; the library consumes it once.
    @Published public private(set) var openRequest: OpenRequest?
    /// Waiting for the first refresh started at or after `generation` to deliver rows.
    private var pendingOpen: (request: OpenRequest, generation: Int, onUnavailable: (() -> Void)?)?
    private var openToken = 0
    /// Test seam: replaces the disk catalog read.
    var loadRowsOverride: (@MainActor () async throws -> [ScarecrowMacRecordingRow])?

    public init(recordingsDirectory: URL, initialRows: [ScarecrowMacRecordingRow] = [],
                defaults: UserDefaults = .standard) {
        let standardized = recordingsDirectory.standardizedFileURL
        self.recordingsDirectory = standardized
        self.defaults = defaults
        let dismissals = ScarecrowRecoveryNoticeDismissalStore(defaults: defaults, root: standardized)
        self.recoveryDismissalStore = dismissals
        self.recoveryNoticeDismissal = dismissals.load()
        let store = ScarecrowLibraryReadingStateStore(root: standardized)
        self.readingStore = store
        var restored = store.load()
        restored.selection = nil
        self.readingState = restored
        self.query = restored.query
        self.filter = Filter(rawValue: restored.filter) ?? .all
        self.rows = initialRows
        self.catalog = ScarecrowMacRecordingCatalog(recordingsDirectory: standardized)
        self.metadataStore = ScarecrowMacRecordingMetadataStore(recordingsDirectory: standardized)
        let ordinary = playback, recovery = recoveryPlayer
        recovery.willPlay = { ordinary.stop() }
        playbackSink = ordinary.$recordingID.dropFirst().sink { id in
            if id != nil { MainActor.assumeIsolated { recovery.stop() } }
        }
    }

    public func configureSearch(client: ScarecrowRecordingDocumentClient) {
        searchOperation = { try await client.search(query: $0, cursor: $1) }
    }

    func configureSearch(operation: @escaping (String, String?) async throws -> ScarecrowRecordingSearchPage) {
        searchOperation = operation
    }

    public var visibleRows: [ScarecrowMacRecordingRow] {
        rows.filter { row in
            let matchesFilter: Bool
            switch filter {
            case .all: matchesFilter = true
            case .active: matchesFilter = row.processingState == .active
            case .processing: matchesFilter = row.processingState == .processing || row.processingState == .awaitingDecision
            case .ready: matchesFilter = row.processingState == .complete
            case .interrupted: matchesFilter = [.interrupted, .interruptedRecording, .interruptedRecordingManual].contains(row.processingState)
            case .recovery: matchesFilter = row.needsRecovery
            }
            let matchesTitle = row.name.localizedCaseInsensitiveContains(effectiveQuery)
            return matchesFilter && (effectiveQuery.isEmpty || matchesTitle || searchResults.contains { $0.address == row.canonicalDirectoryName })
        }
    }

    public func search(_ text: String) {
        searchTask?.cancel(); searchGeneration += 1
        let token = searchGeneration
        query = String(text.prefix(1024))
        if readingState.query != query { readingState.query = query; persistReadingState() }
        searchResults = []; searchError = nil; searchIncomplete = false
        guard !effectiveQuery.isEmpty else { isSearching = false; return }
        guard let searchOperation else {
            searchError = "Transcript search is unavailable. Title matches only."
            searchIncomplete = true; isSearching = false; return
        }
        let query = effectiveQuery
        isSearching = true
        searchTask = Task {
            do {
                try await Task.sleep(for: .milliseconds(200))
                var cursor: String?
                var seen = Set<String>()
                var count = 0
                repeat {
                    try Task.checkCancellation()
                    let page = try await searchOperation(query, cursor)
                    guard token == searchGeneration, !Task.isCancelled else { return }
                    for result in page.results where !searchResults.contains(where: { $0.address == result.address }) {
                        searchResults.append(result)
                        if !rows.contains(where: { $0.canonicalDirectoryName == result.address }) {
                            searchIncomplete = true
                            searchError = "A matching recording is missing from the current catalog. Refresh the library."
                        }
                    }
                    searchIncomplete = searchIncomplete || page.isIncomplete
                    count += 1
                    guard count < 500 else {
                        searchIncomplete = true
                        searchError = "Search reached its scan limit. Narrow your query."
                        break
                    }
                    if page.hasMore {
                        guard let next = page.nextCursor, seen.insert(next).inserted else {
                            throw ScarecrowBridgeClientError.invalidFrame
                        }
                        cursor = next
                    } else { cursor = nil }
                } while cursor != nil
            } catch is CancellationError { return }
            catch {
                guard token == searchGeneration else { return }
                searchIncomplete = true
                searchError = "Transcript search is incomplete. \(error.localizedDescription)"
            }
            if token == searchGeneration { isSearching = false }
        }
    }

    public func reconfigure(recordingsDirectory: URL) {
        cancelAutomaticTitles()
        flushReadingState()
        libraryGeneration += 1
        searchTask?.cancel(); searchGeneration += 1
        query = ""; searchResults = []; searchError = nil; searchIncomplete = false; isSearching = false
        searchOperation = nil
        cancelOpenRequest()
        rows = []
        let standardized = recordingsDirectory.standardizedFileURL
        self.recordingsDirectory = standardized
        readingSaveTask?.cancel(); playback.stop(); recoveryPlayer.stop()
        readingStore = ScarecrowLibraryReadingStateStore(root: standardized)
        recoveryDismissalStore = .init(defaults: defaults, root: standardized)
        recoveryNoticeDismissal = recoveryDismissalStore.load()
        readingState = readingStore.load(); query = readingState.query
        filter = Filter(rawValue: readingState.filter) ?? .all
        catalog = ScarecrowMacRecordingCatalog(recordingsDirectory: standardized)
        metadataStore = ScarecrowMacRecordingMetadataStore(recordingsDirectory: standardized)
        refresh()
    }

    public func refresh() {
        refreshGeneration += 1
        let generation = refreshGeneration
        isRefreshing = true
        errorMessage = nil
        let catalog = catalog
        let recordingsDirectory = recordingsDirectory
        Task {
            do {
                let loadedRows: [ScarecrowMacRecordingRow]
                if let loadRowsOverride {
                    loadedRows = try await loadRowsOverride()
                } else {
                    loadedRows = try await Task.detached {
                        ScarecrowImportMarkerRecovery(recordingsDirectory: recordingsDirectory).recoverCompletedImports()
                        return try catalog.load()
                    }.value
                }
                guard generation == refreshGeneration else { return }
                rows = loadedRows
                retainExistingReadingState()
                resolvePendingOpen(after: generation, loaded: true)
                if !query.isEmpty { search(query) }
            } catch {
                guard generation == refreshGeneration else { return }
                errorMessage = "Recordings could not be refreshed."
                resolvePendingOpen(after: generation, loaded: false)
            }
            if generation == refreshGeneration { isRefreshing = false }
        }
    }

    /// Opens a recording on `tab` once a refresh started now lists its folder.
    ///
    /// `address` may be a folder name or a full path; only the folder name is matched.
    /// The request is decided by the first refresh that completes after it: a catalog
    /// without that folder, or a failed read, drops it rather than leaving it to
    /// hijack a later selection.
    public func requestOpen(address: String, tab: String = "Summary", reviewTimedOut: Bool = false,
                            onUnavailable: (() -> Void)? = nil) {
        cancelOpenRequest()
        guard let folder = Self.folderName(address) else { refresh(); onUnavailable?(); return }
        openToken += 1
        refresh()
        pendingOpen = (OpenRequest(address: folder, tab: tab, reviewTimedOut: reviewTimedOut, token: openToken), refreshGeneration, onUnavailable)
    }

    /// Drops any open request, waiting or matched.
    public func cancelOpenRequest() {
        pendingOpen = nil
        openRequest = nil
    }

    /// Drops a request still waiting for its catalog; a matched one is left to its consumer.
    public func cancelPendingOpen() { pendingOpen = nil }

    /// Hands the matched request to its one consumer and clears it.
    func consumeOpenRequest() -> OpenRequest? {
        defer { openRequest = nil }
        return openRequest
    }

    private func resolvePendingOpen(after generation: Int, loaded: Bool) {
        guard let pending = pendingOpen, generation >= pending.generation else { return }
        pendingOpen = nil
        if loaded, rows.contains(where: { $0.canonicalDirectoryName == pending.request.address }) {
            openRequest = pending.request
        } else {
            pending.onUnavailable?()
        }
    }

    /// The last path component of a folder name or path, or nil when none remains.
    static func folderName(_ address: String) -> String? {
        let folder = (address.trimmingCharacters(in: .whitespacesAndNewlines) as NSString).lastPathComponent
        return folder.isEmpty || folder == "/" || folder == "." || folder == ".." ? nil : folder
    }

    /// Saves metadata and reports completion to the editor before it dismisses or clears its draft.
    /// A repeated submit while this identity is saving is rejected without starting another write.
    @discardableResult
    public func saveMetadata(sessionID: String, displayTitle: String?, details: String?, editingTitle: Bool? = nil) async -> Bool {
        guard metadataSaveSessionID == nil else { return false }
        metadataSaveSessionID = sessionID
        metadataSavingSessionID = sessionID
        metadataSaveError = nil
        errorMessage = nil
        let store = metadataStore; let root = recordingsDirectory
        let libraryToken = libraryGeneration
        defer {
            if metadataSaveSessionID == sessionID {
                metadataSaveSessionID = nil
                metadataSavingSessionID = nil
            }
        }
        do {
            try await Task.detached {
                let lease = try ScarecrowRecordingArchiveOperations.beginRead(root: root, recordingID: sessionID)
                defer { lease.close() }
                try lease.validate()
                try store.update(sessionID: sessionID, displayTitle: displayTitle, details: details,
                                 manualTitle: editingTitle ?? true, preserveDetails: editingTitle == true)
            }.value
            guard libraryToken == libraryGeneration else {
                metadataSaveError =
                    "The recordings library changed while these details were saving. Review and retry."
                return false
            }
            refresh()
            return true
        } catch {
            guard libraryToken == libraryGeneration else {
                metadataSaveError =
                    "The recordings library changed while these details were saving. Review and retry."
                return false
            }
            metadataSaveError = "Recording details could not be saved."
            errorMessage = metadataSaveError
            return false
        }
    }

    /// Compatibility action for non-editor callers that do not need an observable result.
    public func updateMetadata(sessionID: String, displayTitle: String?, details: String?) {
        Task { _ = await saveMetadata(sessionID: sessionID, displayTitle: displayTitle, details: details) }
    }

    public func reportActionError(_ message: String) { errorMessage = message }

    public func clearMetadataSaveError() {
        metadataSaveError = nil
        errorMessage = nil
    }
}

struct ScarecrowMacSharePayload: Identifiable {
    let id = UUID()
    let url: URL
}

extension ScarecrowMacRecordingsViewModel {
    public struct AutomaticTitleUndo: Equatable, Sendable {
        public let address: String
        public let receipt: ScarecrowAutonameReceipt
        public let libraryGeneration: Int
    }
    public var isAutomaticallyTitling: Bool { !automaticTitleTasks.isEmpty }
    public func cancelAutomaticTitles() { for (_, task) in automaticTitleTasks.values { task.cancel() } }
    public func automaticTitle(afterCompletion address: String?, bridge: any ScarecrowBridgeServing,
                               preferences: ScarecrowRecordingDefaults) {
        guard preferences.automaticTitles, let address, let folder = Self.folderName(address) else { return }
        startTitle(folder, bridge: bridge, preferences: preferences, explicit: false)
    }

    func canSuggestTitle(for row: ScarecrowMacRecordingRow) -> Bool {
        row.processingState == .complete && row.displayTitle == nil && automaticTitleTasks[row.canonicalDirectoryName] == nil
    }

    func suggestTitle(for row: ScarecrowMacRecordingRow, bridge: any ScarecrowBridgeServing,
                      preferences: ScarecrowRecordingDefaults) {
        guard canSuggestTitle(for: row) else { return }
        startTitle(row.canonicalDirectoryName, bridge: bridge, preferences: preferences, explicit: true)
    }

    private func startTitle(_ folder: String, bridge: any ScarecrowBridgeServing,
                            preferences: ScarecrowRecordingDefaults, explicit: Bool) {
        guard automaticTitleTasks[folder] == nil else { return }
        let token = UUID(); let generation = libraryGeneration
        automaticTitleTasks[folder] = (token, Task { [weak self] in
            guard let self else { return }
            defer { if automaticTitleTasks[folder]?.0 == token { automaticTitleTasks.removeValue(forKey: folder) } }
            await generateAutomaticTitle(folder, bridge: bridge, preferences: preferences, generation: generation, explicit: explicit)
        })
    }
    private func titleCommand(_ name: String, payload: [String: Any], bridge: any ScarecrowBridgeServing) async throws -> [String: Any] {
        let id = UUID().uuidString
        let response = try await bridge.sendDocumentCommand(name: name, payload: payload, requestID: id)
        guard response.ok, response.command == name, response.requestID == id else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Automatic title request failed.", code: response.errorCode)
        }
        return response.payloadDictionary
    }
    private func titleSnapshot(_ address: String, revision: Int, bridge: any ScarecrowBridgeServing) async throws -> (String, String) {
        let value = try await titleCommand("recording_snapshot", payload: ["recording_id": address, "expected_revision": revision], bridge: bridge)
        guard value["recording_id"] as? String == address, recordingWireInteger(value["revision"]) == revision,
              let source = value["source_digest"] as? String, let projection = value["projection_digest"] as? String,
              [source, projection].allSatisfy({ $0.count == 64 && $0.allSatisfy { "0123456789abcdef".contains($0) } }) else { throw ScarecrowBridgeClientError.invalidFrame }
        return (source, projection)
    }
    private func generateAutomaticTitle(_ address: String, bridge: any ScarecrowBridgeServing,
                                        preferences: ScarecrowRecordingDefaults, generation: Int, explicit: Bool) async {
        let store = metadataStore; let root = recordingsDirectory; let catalog = catalog
        let intent = UUID().uuidString.lowercased()
        var admitted = false
        do {
            automaticTitleStatus = "Preparing automatic title…"
            let rows = try await Task.detached { try catalog.load() }.value
            guard let row = rows.first(where: { $0.canonicalDirectoryName == address }), row.processingState == .complete else { throw CancellationError() }
            let expected = try await Task.detached { try store.captureTitleGuard(sessionID: address) }.value
            guard expected.entry?.titleOrigin != "manual" else { automaticTitleStatus = nil; return }
            let document = try await ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: root).loadDocument(sessionID: address)
            guard !document.isReadOnly, !document.hasConflict else { throw ScarecrowBridgeClientError.invalidFrame }
            let preview = try await titleSnapshot(address, revision: document.revision, bridge: bridge)
            guard preview.0 == expected.sourceDigest else { throw ScarecrowBridgeClientError.invalidFrame }
            if let receipt = expected.entry?.titleReceipt, receipt.sourceDigest == preview.0,
               receipt.projectionDigest == preview.1, receipt.sourceFingerprint == expected.sourceFingerprint {
                automaticTitleStatus = nil; return
            }
            let dateFormatter = DateFormatter(); dateFormatter.locale = Locale(identifier: "en_US_POSIX")
            dateFormatter.calendar = Calendar(identifier: .gregorian); dateFormatter.dateFormat = "yyyy-MM-dd"
            let date = dateFormatter.string(from: row.recordedAt)
            try Task.checkCancellation()
            guard generation == libraryGeneration, explicit || preferences.automaticTitles else { throw CancellationError() }
            let request: [String: Any] = ["recording_id": address, "expected_revision": document.revision,
                "expected_source_sha256": preview.0, "expected_projection_digest": preview.1,
                "intent_id": intent, "kind": "title", "system": "Return one descriptive local title.",
                "template": ["title_contract": 1, "date": date]]
            let admission = try await titleCommand("archive_job_admit", payload: request, bridge: bridge)
            guard let digest = admission["intent_digest"] as? String, digest.count == 64 else { throw ScarecrowBridgeClientError.invalidFrame }
            admitted = true
            automaticTitleStatus = "Generating automatic title locally…"
            var status = try await titleCommand("archive_job_start", payload: ["intent_id": intent], bridge: bridge)
            let deadline = ContinuousClock.now + .seconds(150)
            while true {
                try Task.checkCancellation()
                guard generation == libraryGeneration, explicit || preferences.automaticTitles else { throw CancellationError() }
                guard status["intent_id"] as? String == intent, status["intent_digest"] as? String == digest,
                      status["kind"] as? String == "title", let state = status["state"] as? String else { throw ScarecrowBridgeClientError.invalidFrame }
                if state == "completed" { break }
                guard ["running", "admitted", "deferred"].contains(state), ContinuousClock.now < deadline else {
                    throw ScarecrowBridgeClientError.commandFailed("Automatic title was unavailable or cancelled.", code: status["error"] as? String)
                }
                try await Task.sleep(for: .milliseconds(200))
                status = try await titleCommand(state == "deferred" ? "archive_job_start" : "archive_job_status", payload: ["intent_id": intent], bridge: bridge)
            }
            guard let path = status["result_path"] as? String else { throw ScarecrowBridgeClientError.invalidFrame }
            let title = try await Task.detached {
                try store.titleProposal(sessionID: address, intentID: intent, path: path, intentDigest: digest,
                                        sourceDigest: preview.0, projectionDigest: preview.1, revision: document.revision, date: date)
            }.value
            let current = try await titleSnapshot(address, revision: document.revision, bridge: bridge)
            guard current == preview else { throw ScarecrowBridgeClientError.commandFailed("Recording changed before title publication.") }
            try Task.checkCancellation()
            guard generation == libraryGeneration, explicit || preferences.automaticTitles else { throw CancellationError() }
            automaticTitleStatus = "Saving automatic title…"
            let child = Task.detached {
                try store.applyGenerated(sessionID: address, title: title, intentID: intent, projectionDigest: preview.1, guard: expected)
            }
            let receipt = try await withTaskCancellationHandler {
                try await child.value
            } onCancel: { child.cancel() }
            automaticTitleUndo = .init(address: address, receipt: receipt, libraryGeneration: generation)
            automaticTitleStatus = nil; refresh()
        } catch {
            if admitted { _ = try? await titleCommand("archive_job_cancel", payload: ["intent_id": intent], bridge: bridge) }
            // A failed or unavailable title keeps the default name quietly: no banner, only a content-free log line.
            if !(error is CancellationError) { ScarecrowLog.shared.warning(ScarecrowLogCategory.ui, "Automatic title skipped (reason=\(automaticTitleFailureReason(error)))") }
            if generation == libraryGeneration { automaticTitleStatus = nil }
        }
    }
    public func undoAutomaticTitle(_ value: AutomaticTitleUndo) async {
        guard value.libraryGeneration == libraryGeneration else {
            errorMessage = "The recordings library changed. Automatic title Undo was not applied."
            return
        }
        let store = metadataStore; let generation = libraryGeneration
        do {
            try await Task.detached { try store.undoGenerated(sessionID: value.address, intentID: value.receipt.intentID) }.value
            if generation == libraryGeneration { automaticTitleUndo = nil; refresh() }
        } catch { if generation == libraryGeneration { errorMessage = "The title changed since automatic naming. Undo was not applied." } }
    }
}
