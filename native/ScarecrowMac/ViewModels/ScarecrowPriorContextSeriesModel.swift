import Foundation

public struct ScarecrowPriorContextSeries: Equatable, Identifiable, Sendable {
    public let id: String
    public let name: String
    public let enabled: Bool
    public let memberCount: Int
}

public struct ScarecrowPriorContextSeriesCatalog: Equatable, Sendable {
    public let status: String
    public let revision: Int
    public let defaultSeriesID: String?
    public let series: [ScarecrowPriorContextSeries]
}

public struct ScarecrowPriorContextStagedMember: Equatable, Identifiable, Sendable {
    public let targetKey: String
    public let address: String
    public let date: String
    public let title: String
    public let verified: Bool

    public var id: String { targetKey }

    public var candidate: ScarecrowPriorContextCandidate {
        ScarecrowPriorContextCandidate(
            targetKey: targetKey, title: title, date: date, address: address)
    }
}

public struct ScarecrowPriorContextSeriesStage: Equatable, Sendable {
    public let seriesID: String
    public let revision: Int
    public let members: [ScarecrowPriorContextStagedMember]
    public let complete: Bool
    public let pending: Int
    public let ineligible: Int
}

public struct ScarecrowPriorContextBrowse: Equatable, Sendable {
    public let recordingKey: String
    public let candidates: [ScarecrowPriorContextCandidate]
    public let complete: Bool
    public let reason: String
    public let eligibleCount: Int
}

public struct ScarecrowPriorContextMaterialization: Equatable, Sendable {
    public let recordingKey: String
    public let complete: Bool
    public let linked: Int
    public let pending: Int
    public let unavailable: Int
}

@MainActor
public extension ScarecrowPriorContextService {
    func undoInheritedRemove(address: String?, expectedRecordingKey: String,
                             targetKey: String, expectedDecidedAt: String) async throws {
        throw ScarecrowBridgeClientError.commandFailed(
            "This recorder cannot restore inherited connections.", code: "unsupported_capability")
    }

    func listSeries() async throws -> ScarecrowPriorContextSeriesCatalog { throw unsupportedSeries() }
    func createSeries(name: String, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesCatalog { throw unsupportedSeries() }
    func setDefaultSeries(_ seriesID: String?, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesCatalog { throw unsupportedSeries() }
    func setSeriesEnabled(_ enabled: Bool, seriesID: String, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesCatalog { throw unsupportedSeries() }
    func stageSeries(seriesID: String, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesStage { throw unsupportedSeries() }
    func browse(address: String?, limit: Int) async throws -> ScarecrowPriorContextBrowse { throw unsupportedSeries() }
    func materializeSeries(startToken: String) async throws -> ScarecrowPriorContextMaterialization { throw unsupportedSeries() }

    private func unsupportedSeries() -> ScarecrowBridgeClientError {
        .commandFailed("This recorder does not support remembered series.", code: "unsupported_capability")
    }
}

/// Stages the selected series before Start and resolves late member hints off the socket lane.
@MainActor
public final class ScarecrowPriorContextSeriesModel: ObservableObject {
    public enum CapabilityState: Equatable { case checking, supported, unsupported }

    @Published public private(set) var capabilityState: CapabilityState
    @Published public private(set) var catalog = ScarecrowPriorContextSeriesCatalog(
        status: "unavailable", revision: 0, defaultSeriesID: nil, series: [])
    @Published public private(set) var selectedSeriesID: String?
    @Published public private(set) var stage: ScarecrowPriorContextSeriesStage?
    @Published public private(set) var browseCandidates: [ScarecrowPriorContextCandidate] = []
    @Published public private(set) var isLoading = false
    @Published public private(set) var isSaving = false
    @Published public private(set) var isBrowsing = false
    @Published public private(set) var isResolving = false
    @Published public private(set) var startsWithoutSeries = false
    @Published public private(set) var message: String?

    private let service: ScarecrowPriorContextService
    private var supportedPeer: Bool
    private var captureActive = false
    private var generation = 0
    private var stageTask: Task<Void, Never>?
    private var preparedSettings: [String: Any]?

    public init(service: ScarecrowPriorContextService, isSupported: Bool) {
        self.service = service
        self.supportedPeer = isSupported
        self.capabilityState = isSupported ? .checking : .unsupported
    }

    public var hasWritableCatalog: Bool { catalog.status == "absent" || catalog.status == "ok" }
    public var isPreStart: Bool { !captureActive }
    public var requiresPreparation: Bool {
        guard supportedPeer, !captureActive else { return false }
        guard !startsWithoutSeries else { return false }
        if isSaving { return true }
        guard selectedSeriesID != nil else { return false }
        return capabilityState == .checking || isLoading || !hasWritableCatalog
            || stage == nil || stage?.revision != catalog.revision || stageTask != nil
    }
    public var selectedSeries: ScarecrowPriorContextSeries? {
        catalog.series.first { $0.id == selectedSeriesID }
    }

    /// Context's fallback is visible only while the selection blocks Start.
    public var contextSeriesCaption: String? {
        selectedSeries?.name ?? (requiresPreparation ? "Series not ready" : nil)
    }

    public var contextAccessibilityLabel: String {
        if let selectedSeries { return "Context, series \(selectedSeries.name)" }
        return requiresPreparation ? "Context, series not ready" : "Context"
    }

    private func invalidateRequests() {
        generation += 1
        stageTask?.cancel()
        stageTask = nil
        isLoading = false
        isSaving = false
        isBrowsing = false
        isResolving = false
    }

    public func contextChanged(isSupported: Bool, captureIsActive: Bool) {
        invalidateRequests()
        supportedPeer = isSupported
        captureActive = isSupported && captureIsActive
        startsWithoutSeries = false
        stage = nil
        browseCandidates = []
        message = nil
        guard isSupported else {
            capabilityState = .unsupported
            catalog = .init(status: "unsupported", revision: 0, defaultSeriesID: nil, series: [])
            return
        }
        capabilityState = .checking
        Task { await refresh() }
    }

    public func refresh() async {
        guard supportedPeer else { capabilityState = .unsupported; return }
        invalidateRequests()
        let token = generation
        isLoading = true
        message = nil
        defer { if token == generation { isLoading = false } }
        do {
            let fresh = try await service.listSeries()
            guard token == generation, supportedPeer else { return }
            catalog = fresh
            capabilityState = .supported
            selectedSeriesID = fresh.defaultSeriesID
            if let id = selectedSeriesID, hasWritableCatalog, !captureActive {
                await loadStage(id: id, revision: fresh.revision, token: token)
            } else {
                stage = nil
            }
        } catch {
            guard token == generation else { return }
            if Self.isUnsupported(error) {
                capabilityState = .unsupported
                catalog = .init(status: "unsupported", revision: 0, defaultSeriesID: nil, series: [])
                selectedSeriesID = nil
                stage = nil
            } else {
                capabilityState = .supported
                catalog = .init(status: "unavailable", revision: catalog.revision,
                                defaultSeriesID: nil, series: [])
                stage = nil
                message = "Remembered series could not be refreshed. Try again."
            }
        }
    }

    public func setStartsWithoutSeries(_ skip: Bool) {
        guard supportedPeer, !captureActive, !isSaving, startsWithoutSeries != skip else { return }
        startsWithoutSeries = skip
        preparedSettings = nil
        invalidateRequests()
        stage = nil
        if !skip { Task { await refresh() } }
    }

    public func chooseDefault(_ seriesID: String?) {
        guard supportedPeer, hasWritableCatalog, !captureActive, !isSaving,
              seriesID == nil || catalog.series.contains(where: { $0.id == seriesID }) else { return }
        startsWithoutSeries = false
        invalidateRequests()
        let token = generation
        preparedSettings = nil
        stage = nil
        isSaving = true
        message = nil
        Task { [weak self] in
            guard let self else { return }
            defer { if token == generation { isSaving = false } }
            do {
                var fresh = catalog
                if let seriesID,
                   let item = catalog.series.first(where: { $0.id == seriesID }), !item.enabled {
                    fresh = try await service.setSeriesEnabled(
                        true, seriesID: seriesID, expectedRevision: fresh.revision)
                    guard token == generation else { return }
                    catalog = fresh
                }
                fresh = try await service.setDefaultSeries(seriesID, expectedRevision: fresh.revision)
                guard token == generation else { return }
                catalog = fresh
                selectedSeriesID = fresh.defaultSeriesID
                if let selected = selectedSeriesID {
                    await loadStage(id: selected, revision: fresh.revision, token: token)
                }
            } catch {
                guard token == generation else { return }
                message = Self.isRevisionConflict(error)
                    ? "Series changed elsewhere. Refresh before choosing it."
                    : "Couldn't save the series choice. Try again."
            }
        }
    }

    public func createSeries(name: String) async -> Bool {
        guard supportedPeer, hasWritableCatalog, !captureActive, !isSaving else { return false }
        startsWithoutSeries = false
        invalidateRequests()
        let token = generation
        preparedSettings = nil
        isSaving = true
        message = nil
        defer { if token == generation { isSaving = false } }
        do {
            let fresh = try await service.createSeries(name: name, expectedRevision: catalog.revision)
            guard token == generation else { return false }
            catalog = fresh
            selectedSeriesID = fresh.defaultSeriesID
            if let selected = selectedSeriesID {
                await loadStage(id: selected, revision: fresh.revision, token: token)
            }
            return token == generation
        } catch {
            guard token == generation else { return false }
            message = Self.isRevisionConflict(error)
                ? "Series changed elsewhere. Refresh before creating one."
                : "Couldn't create the series. Try another name."
            return false
        }
    }

    public func setSelectedSeriesEnabled(_ enabled: Bool) {
        guard let item = selectedSeries, !isSaving, hasWritableCatalog else { return }
        startsWithoutSeries = false
        invalidateRequests()
        let token = generation
        preparedSettings = nil
        isSaving = true
        Task { [weak self] in
            guard let self else { return }
            defer { if token == generation { isSaving = false } }
            do {
                let fresh = try await service.setSeriesEnabled(
                    enabled, seriesID: item.id, expectedRevision: catalog.revision)
                guard token == generation else { return }
                catalog = fresh
                selectedSeriesID = catalog.defaultSeriesID
                if let selected = selectedSeriesID {
                    await loadStage(id: selected, revision: catalog.revision, token: token)
                } else {
                    stage = nil
                }
            } catch {
                guard token == generation else { return }
                message = "Couldn't update the series. Refresh and try again."
            }
        }
    }

    public func prepareStartSettings() -> [String: Any]? {
        guard !startsWithoutSeries else { preparedSettings = nil; return nil }
        guard !captureActive, capabilityState == .supported, hasWritableCatalog,
              let seriesID = selectedSeriesID,
              catalog.defaultSeriesID == seriesID,
              let stage, stage.seriesID == seriesID, stage.revision == catalog.revision,
              stage.members.count <= 3 else { return nil }
        let token = UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
        let settings: [String: Any] = [
            "series_id": seriesID,
            "registry_revision": catalog.revision,
            "start_token": token,
            "members": stage.members.map { member in
                [
                    "recording_key": member.targetKey,
                    "address_hint": member.address,
                    "date_hint": member.date,
                    "title": member.title,
                    "verified": member.verified,
                ] as [String: Any]
            },
        ]
        preparedSettings = settings
        return settings
    }

    public func startFailed() {
        guard preparedSettings != nil else { return }
        preparedSettings = nil
        guard supportedPeer, !captureActive else { return }
        invalidateRequests()
        stage = nil
        Task { await refresh() }
    }

    public func captureStarted() {
        let settings = preparedSettings
        invalidateRequests()
        captureActive = true
        startsWithoutSeries = false
        preparedSettings = nil
        guard let settings, let token = settings["start_token"] as? String else { return }
        isResolving = true
        message = "Checking earlier recordings…"
        let requestGeneration = generation
        Task { [weak self] in
            guard let self else { return }
            defer { if requestGeneration == generation { isResolving = false } }
            do {
                var response: ScarecrowPriorContextMaterialization?
                for attempt in 1...3 {
                    let result = try await service.materializeSeries(startToken: token)
                    guard requestGeneration == generation else { return }
                    response = result
                    guard result.pending > 0 || !result.complete else { break }
                    guard attempt < 3 else { break }
                    message = "Still checking earlier recordings (retry \(attempt) of 2)…"
                    try? await Task.sleep(for: .milliseconds(200))
                    guard !Task.isCancelled, requestGeneration == generation else { return }
                }
                guard let response else { return }
                if response.pending > 0 {
                    message = "Earlier recordings are still pending. Try checking again later."
                } else if response.unavailable > 0 {
                    message = "Some earlier recordings are unavailable; their context was skipped."
                } else if response.linked > 0 {
                    message = "Earlier recordings are linked to this capture."
                } else if !response.complete {
                    message = "Earlier-recording context is incomplete. Try checking again later."
                } else {
                    message = nil
                }
                await refreshCatalogAfterCapture(token: requestGeneration)
            } catch {
                guard requestGeneration == generation else { return }
                message = "Earlier recordings are still pending. Refresh the series status later."
            }
        }
    }

    public func captureEnded() {
        invalidateRequests()
        captureActive = false
        startsWithoutSeries = false
        preparedSettings = nil
        browseCandidates = []
        Task { await refresh() }
    }

    public func browseEarlier() async {
        guard supportedPeer, captureActive, !isBrowsing else { return }
        invalidateRequests()
        let token = generation
        isBrowsing = true
        message = nil
        defer { if token == generation { isBrowsing = false } }
        do {
            let result = try await service.browse(address: nil, limit: 20)
            guard token == generation else { return }
            browseCandidates = result.candidates
            message = result.complete
                ? (result.candidates.isEmpty ? "No completed earlier recordings are eligible." : "Showing eligible earlier recordings.")
                : "Showing partial results while the library scan continues."
        } catch {
            guard token == generation else { return }
            message = "Earlier recordings could not be checked. Try again."
        }
    }

    private func loadStage(id: String, revision: Int, token: Int) async {
        stageTask?.cancel()
        stageTask = Task { [weak self] in
            guard let self else { return }
            do {
                let result = try await service.stageSeries(seriesID: id, expectedRevision: revision)
                guard token == generation, selectedSeriesID == id,
                      result.revision == catalog.revision else { return }
                stage = result
                if result.pending > 0 || !result.complete {
                    message = "Some earlier recordings are still being checked. Their links will finish after Start."
                } else if result.members.isEmpty {
                    message = "This series has no completed earlier recordings yet."
                } else if result.ineligible > 0 {
                    message = "Some series recordings are active, incomplete or unavailable and were skipped."
                } else {
                    message = nil
                }
            } catch {
                guard token == generation else { return }
                stage = nil
                message = Self.isRevisionConflict(error)
                    ? "Series changed elsewhere. Refresh before starting."
                    : "Earlier recordings could not be staged. Refresh before starting."
            }
        }
        await stageTask?.value
        if token == generation { stageTask = nil }
    }

    private func refreshCatalogAfterCapture(token: Int) async {
        guard token == generation else { return }
        do {
            let fresh = try await service.listSeries()
            guard token == generation else { return }
            catalog = fresh
            selectedSeriesID = fresh.defaultSeriesID
        } catch {
            guard token == generation else { return }
            message = "This capture is saved; the next series choice needs a refresh."
        }
    }

    private static func isUnsupported(_ error: Error) -> Bool {
        guard case ScarecrowBridgeClientError.commandFailed(_, let code) = error else { return false }
        return code == "unsupported_capability" || code == "invalid_command"
    }

    private static func isRevisionConflict(_ error: Error) -> Bool {
        guard case ScarecrowBridgeClientError.commandFailed(_, let code) = error else { return false }
        return code == "stale"
    }
}
