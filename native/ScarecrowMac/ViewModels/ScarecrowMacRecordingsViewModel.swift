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
    private var catalog: ScarecrowMacRecordingCatalog
    private var metadataStore: ScarecrowMacRecordingMetadataStore
    private var refreshGeneration = 0

    public init(recordingsDirectory: URL) {
        let standardized = recordingsDirectory.standardizedFileURL
        self.recordingsDirectory = standardized
        self.catalog = ScarecrowMacRecordingCatalog(recordingsDirectory: standardized)
        self.metadataStore = ScarecrowMacRecordingMetadataStore(recordingsDirectory: standardized)
    }

    public func reconfigure(recordingsDirectory: URL) {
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
        Task {
            do {
                try await Task.detached {
                    try store.update(sessionID: sessionID, displayTitle: displayTitle, details: details)
                }.value
                refresh()
            } catch {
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
