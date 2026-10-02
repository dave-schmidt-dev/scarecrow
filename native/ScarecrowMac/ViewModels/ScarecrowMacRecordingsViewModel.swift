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
    @Published public private(set) var recordingsDirectory: URL
    public enum Filter: String, CaseIterable { case all = "All", active = "Active", processing = "Processing", ready = "Ready", interrupted = "Interrupted" }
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
        Task {
            do {
                let loadedRows = try await Task.detached { try catalog.load() }.value
                guard generation == refreshGeneration else { return }
                rows = loadedRows
                if !query.isEmpty { search(query) }
            } catch {
                guard generation == refreshGeneration else { return }
                errorMessage = "Recordings could not be refreshed."
            }
            if generation == refreshGeneration { isRefreshing = false }
        }
    }

    public func updateMetadata(sessionID: String, displayTitle: String?, details: String?) {
        errorMessage = nil
        let store = metadataStore
        let libraryToken = libraryGeneration
        Task {
            do {
                try await Task.detached {
                    try store.update(sessionID: sessionID, displayTitle: displayTitle, details: details)
                }.value
                guard libraryToken == libraryGeneration else { return }
                refresh()
            } catch {
                guard libraryToken == libraryGeneration else { return }
                errorMessage = "Recording details could not be saved."
            }
        }
    }

    public func reportActionError(_ message: String) { errorMessage = message }
}

struct ScarecrowMacSharePayload: Identifiable {
    let id = UUID()
    let url: URL
}
