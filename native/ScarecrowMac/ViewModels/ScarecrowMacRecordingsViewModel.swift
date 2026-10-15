import AppKit
import AVFAudio
import CloudKit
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
    @Published public var filter: Filter = .all
    @Published public private(set) var query = ""
    @Published public private(set) var searchResults: [ScarecrowRecordingSearchResult] = []
    @Published public private(set) var isSearching = false
    @Published public private(set) var searchIncomplete = false
    @Published public private(set) var searchError: String?
    private var searchGeneration = 0
    private var searchTask: Task<Void, Never>?
    private var searchOperation: ((String, String?) async throws -> ScarecrowRecordingSearchPage)?
    private var libraryGeneration = 0
    private var catalog: ScarecrowMacRecordingCatalog
    private var metadataStore: ScarecrowMacRecordingMetadataStore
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
    private var pendingOpen: (request: OpenRequest, generation: Int)?
    private var openToken = 0
    /// Test seam: replaces the disk catalog read.
    var loadRowsOverride: (@MainActor () async throws -> [ScarecrowMacRecordingRow])?

    public init(recordingsDirectory: URL, initialRows: [ScarecrowMacRecordingRow] = []) {
        let standardized = recordingsDirectory.standardizedFileURL
        self.recordingsDirectory = standardized
        self.rows = initialRows
        self.catalog = ScarecrowMacRecordingCatalog(recordingsDirectory: standardized)
        self.metadataStore = ScarecrowMacRecordingMetadataStore(recordingsDirectory: standardized)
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
            case .recovery:
                switch row.recoveryDisposition {
                case .legacyReprocess, .legacyUnavailable: matchesFilter = true
                case .none, .nativeResume, .unavailable: matchesFilter = false
                }
            }
            let matchesTitle = row.name.localizedCaseInsensitiveContains(query)
            return matchesFilter && (query.isEmpty || matchesTitle || searchResults.contains { $0.address == row.canonicalDirectoryName })
        }
    }

    public func search(_ text: String) {
        searchTask?.cancel(); searchGeneration += 1
        let token = searchGeneration
        query = text.trimmingCharacters(in: .whitespacesAndNewlines)
        searchResults = []; searchError = nil; searchIncomplete = false
        guard !query.isEmpty else { isSearching = false; return }
        guard let searchOperation else {
            searchError = "Transcript search is unavailable. Title matches only."
            searchIncomplete = true; isSearching = false; return
        }
        let query = query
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
        libraryGeneration += 1
        searchTask?.cancel(); searchGeneration += 1
        query = ""; searchResults = []; searchError = nil; searchIncomplete = false; isSearching = false
        searchOperation = nil
        cancelOpenRequest()
        rows = []
        let standardized = recordingsDirectory.standardizedFileURL
        self.recordingsDirectory = standardized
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
    public func requestOpen(address: String, tab: String = "Summary", reviewTimedOut: Bool = false) {
        cancelOpenRequest()
        guard let folder = Self.folderName(address) else { refresh(); return }
        openToken += 1
        refresh()
        pendingOpen = (OpenRequest(address: folder, tab: tab, reviewTimedOut: reviewTimedOut, token: openToken), refreshGeneration)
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
    public func saveMetadata(sessionID: String, displayTitle: String?, details: String?) async -> Bool {
        guard metadataSaveSessionID == nil else { return false }
        metadataSaveSessionID = sessionID
        metadataSavingSessionID = sessionID
        metadataSaveError = nil
        errorMessage = nil
        let store = metadataStore
        let libraryToken = libraryGeneration
        defer {
            if metadataSaveSessionID == sessionID {
                metadataSaveSessionID = nil
                metadataSavingSessionID = nil
            }
        }
        do {
            try await Task.detached {
                try store.update(sessionID: sessionID, displayTitle: displayTitle, details: details)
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
