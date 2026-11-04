import Combine
import Foundation

// FEAT-PRIOR-CONTEXT P5/P6: connected earlier recordings. Wire shapes follow
// docs/prior-context-command.md; every response retains its recording identity.

/// An earlier recording the runtime suggests connecting.
public struct ScarecrowPriorContextCandidate: Codable, Equatable, Identifiable, Sendable {
    public let targetKey: String
    public let title: String
    public let date: String
    public let address: String
    public let score: Double
    public let families: [String]

    public var id: String { targetKey }

    public init(targetKey: String, title: String, date: String, address: String,
                score: Double = 0, families: [String] = []) {
        self.targetKey = targetKey
        self.title = title
        self.date = date
        self.address = address
        self.score = score
        self.families = families
    }

    enum CodingKeys: String, CodingKey {
        case title, date, address, score, families
        case targetKey = "target_key"
    }
}

/// One direct decision or inherited connection on a recording.
public struct ScarecrowPriorContextLink: Codable, Equatable, Identifiable, Sendable {
    public enum State: String, Codable, Sendable { case confirmed, denied, removed }

    public let targetKey: String
    public let state: State
    public let title: String
    public let date: String
    public let address: String
    public let available: Bool
    public let decidedAt: String
    public let inherited: Bool
    public let viaTitle: String?

    public var id: String { targetKey }

    public init(targetKey: String, state: State, title: String, date: String,
                address: String, available: Bool = true, decidedAt: String = "",
                inherited: Bool = false, viaTitle: String? = nil) {
        self.targetKey = targetKey
        self.state = state
        self.title = title
        self.date = date
        self.address = address
        self.available = available
        self.decidedAt = decidedAt
        self.inherited = inherited
        self.viaTitle = viaTitle
    }

    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        targetKey = try values.decode(String.self, forKey: .targetKey)
        state = try values.decode(State.self, forKey: .state)
        title = try values.decode(String.self, forKey: .title)
        date = try values.decode(String.self, forKey: .date)
        address = try values.decode(String.self, forKey: .address)
        available = try values.decode(Bool.self, forKey: .available)
        decidedAt = try values.decode(String.self, forKey: .decidedAt)
        inherited = try values.decodeIfPresent(Bool.self, forKey: .inherited) ?? false
        viaTitle = try values.decodeIfPresent(String.self, forKey: .viaTitle)
    }

    enum CodingKeys: String, CodingKey {
        case state, title, date, address, available, inherited
        case targetKey = "target_key"
        case decidedAt = "decided_at"
        case viaTitle = "via_title"
    }
}

/// The identity and bounded suggestion set returned by one `suggest` request.
public struct ScarecrowPriorContextSuggestions: Equatable, Sendable {
    public let recordingKey: String
    public let suggestions: [ScarecrowPriorContextCandidate]
    public let complete: Bool
    public let reason: String
    public let eligibleCount: Int
    public let lowScoreCount: Int
    public let bestScore: Double
    public let bestFamilies: [String]

    public init(recordingKey: String, suggestions: [ScarecrowPriorContextCandidate], complete: Bool,
                reason: String = "unknown", eligibleCount: Int = 0, lowScoreCount: Int = 0,
                bestScore: Double = 0, bestFamilies: [String] = []) {
        self.recordingKey = recordingKey
        self.suggestions = suggestions
        self.complete = complete
        self.reason = reason
        self.eligibleCount = eligibleCount
        self.lowScoreCount = lowScoreCount
        self.bestScore = bestScore
        self.bestFamilies = bestFamilies
    }
}

/// The identity, bounded link set, and traversal completeness from one `list` request.
public struct ScarecrowPriorContextLinks: Equatable, Sendable {
    public let recordingKey: String
    public let links: [ScarecrowPriorContextLink]
    public let complete: Bool

    public init(recordingKey: String, links: [ScarecrowPriorContextLink], complete: Bool = true) {
        self.recordingKey = recordingKey
        self.links = links
        self.complete = complete
    }
}

/// The identity and link returned by one `decide` or `remove` request.
public struct ScarecrowPriorContextMutation: Equatable, Sendable {
    public let recordingKey: String
    public let link: ScarecrowPriorContextLink

    public init(recordingKey: String, link: ScarecrowPriorContextLink) {
        self.recordingKey = recordingKey
        self.link = link
    }
}

/// The four `prior_context` actions. Mutations always bind to the identity that
/// produced the candidate or link, including when an explicit address is used.
@MainActor
public protocol ScarecrowPriorContextService: AnyObject {
    var isSupported: Bool { get set }
    func suggest(address: String?, limit: Int) async throws -> ScarecrowPriorContextSuggestions
    func decide(address: String?, expectedRecordingKey: String,
                candidate: ScarecrowPriorContextCandidate,
                state: ScarecrowPriorContextLink.State) async throws -> ScarecrowPriorContextMutation
    func list(address: String?) async throws -> ScarecrowPriorContextLinks
    func remove(address: String?, expectedRecordingKey: String,
                targetKey: String) async throws -> ScarecrowPriorContextMutation
    /// Clears a receipt-guarded inherited-link removal without creating a direct confirmation.
    func undoInheritedRemove(address: String?, expectedRecordingKey: String,
                             targetKey: String, expectedDecidedAt: String) async throws
    func listSeries() async throws -> ScarecrowPriorContextSeriesCatalog
    func createSeries(name: String, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesCatalog
    func setDefaultSeries(_ seriesID: String?, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesCatalog
    func setSeriesEnabled(_ enabled: Bool, seriesID: String, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesCatalog
    func stageSeries(seriesID: String, expectedRevision: Int) async throws -> ScarecrowPriorContextSeriesStage
    func browse(address: String?, limit: Int) async throws -> ScarecrowPriorContextBrowse
    func materializeSeries(startToken: String) async throws -> ScarecrowPriorContextMaterialization
}

/// The "Suggest connected recordings" preference (default on).
public enum ScarecrowPriorContextPreference {
    public static let key = "scarecrow.priorContext.suggest"

    public static func isEnabled(_ defaults: UserDefaults) -> Bool {
        defaults.object(forKey: key) as? Bool ?? true
    }
}

/// Drives the passive capture suggestion: one candidate at a time, never modal.
@MainActor
public final class ScarecrowPriorContextModel: ObservableObject {
    /// Wait after a Name, Context or Participants save before asking.
    public static let saveDebounce: Duration = .seconds(2)
    /// Minimum spacing of transcript-growth polls.
    public static let growthInterval: TimeInterval = 60

    @Published public private(set) var suggestion: ScarecrowPriorContextCandidate?
    @Published public private(set) var isDeciding = false
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var discoveryMessage: String?
    @Published public private(set) var recordingKey: String?

    public var isSupported: Bool {
        didSet {
            service.isSupported = isSupported
            if oldValue != isSupported { invalidateContext() }
        }
    }
    private let service: ScarecrowPriorContextService
    private let defaults: UserDefaults
    public let seriesModel: ScarecrowPriorContextSeriesModel
    private var seriesModelObservation: AnyCancellable?
    private let now: () -> Date
    private var active = false
    private var hiddenKeys: Set<String> = []
    private var lastGrowthPoll: Date?
    private var debounce: Task<Void, Never>?
    private var generation = 0

    public init(service: ScarecrowPriorContextService, isSupported: Bool,
                defaults: UserDefaults = .standard, now: @escaping () -> Date = Date.init) {
        self.service = service
        self.isSupported = isSupported
        self.defaults = defaults
        self.now = now
        let seriesModel = ScarecrowPriorContextSeriesModel(service: service, isSupported: isSupported)
        self.seriesModel = seriesModel
        service.isSupported = isSupported
        self.seriesModelObservation = seriesModel.objectWillChange.sink { [weak self] _ in
            self?.objectWillChange.send()
        }
        if isSupported { Task { await seriesModel.refresh() } }
    }

    var isEnabled: Bool { isSupported && ScarecrowPriorContextPreference.isEnabled(defaults) }

    /// Passive discovery stays quiet until there is a suggestion or actionable feedback.
    var showsLiveDiscovery: Bool {
        suggestion != nil || discoveryMessage != nil || errorMessage != nil
            || seriesModel.isResolving || seriesModel.isBrowsing
            || !seriesModel.browseCandidates.isEmpty || seriesModel.message != nil
    }

    /// A confirmed fresh capture began; earlier candidates no longer apply.
    public func captureStarted() {
        invalidateContext()
        active = true
        seriesModel.captureStarted()
    }

    /// A capture ended or the connection/capability context turned over.
    public func captureEnded() {
        invalidateContext()
        seriesModel.captureEnded()
    }

    /// Rebind after a bridge connection or namespace change. The caller may
    /// keep a still-active capture eligible, but no prior identity survives.
    public func contextChanged(isSupported: Bool, captureIsActive: Bool) {
        if self.isSupported == isSupported {
            invalidateContext()
        } else {
            self.isSupported = isSupported
        }
        active = isSupported && captureIsActive
        seriesModel.contextChanged(isSupported: isSupported, captureIsActive: captureIsActive)
    }

    /// Name, Context or Participants was successfully saved: debounce a poll.
    public func metadataSaved() {
        guard active, isEnabled else { return }
        debounce?.cancel()
        let token = generation
        debounce = Task { [weak self] in
            try? await Task.sleep(for: Self.saveDebounce)
            guard !Task.isCancelled else { return }
            await self?.refresh(token: token)
        }
    }

    /// The transcript grew: ask at most once per `growthInterval`.
    public func transcriptGrew() async {
        guard active, isEnabled else { return }
        if let last = lastGrowthPoll, now().timeIntervalSince(last) < Self.growthInterval { return }
        lastGrowthPoll = now()
        await refresh(token: generation)
    }

    /// Hide the current suggestion for this capture; nothing is persisted.
    public func close() {
        guard let current = suggestion else { return }
        hiddenKeys.insert(current.targetKey)
        suggestion = nil
    }

    public func connect() async { await decide(.confirmed) }
    public func notRelated() async { await decide(.denied) }

    /// Refresh the manual candidate list and save a chosen eligible earlier call.
    public func connectManually(_ candidate: ScarecrowPriorContextCandidate) async {
        await decideManually(candidate, state: .confirmed)
    }

    public func notRelatedManually(_ candidate: ScarecrowPriorContextCandidate) async {
        await decideManually(candidate, state: .denied)
    }

    private func decideManually(_ candidate: ScarecrowPriorContextCandidate,
                               state: ScarecrowPriorContextLink.State) async {
        guard let key = recordingKey, !isDeciding else { return }
        isDeciding = true
        errorMessage = nil
        let token = generation
        defer { if token == generation { isDeciding = false } }
        do {
            let response = try await service.decide(
                address: nil, expectedRecordingKey: key, candidate: candidate, state: state)
            guard token == generation, recordingKey == key, response.recordingKey == key else { return }
            suggestion = nil
            discoveryMessage = "Connected-recording choice saved."
            if !seriesModel.browseCandidates.isEmpty { await seriesModel.browseEarlier() }
        } catch {
            guard token == generation, recordingKey == key else { return }
            errorMessage = "Couldn't save. Try again."
        }
    }

    func refresh(token: Int) async {
        guard active, isEnabled, suggestion == nil, !isDeciding, token == generation else { return }
        let response: ScarecrowPriorContextSuggestions
        do {
            response = try await service.suggest(address: nil, limit: 3)
        } catch {
            guard active, token == generation else { return }
            discoveryMessage = isSupported
                ? "Earlier recordings could not be checked. Try Browse earlier recordings."
                : "This recorder does not support connected recordings."
            return  // a missed poll is retried on the next save or growth tick
        }
        guard active, token == generation, suggestion == nil else { return }
        guard adoptIdentity(response.recordingKey, token: token) else { return }
        suggestion = response.suggestions.first { !hiddenKeys.contains($0.targetKey) }
        discoveryMessage = nil  // Passive no-match and partial scans need no owner action.
    }

    private func decide(_ state: ScarecrowPriorContextLink.State) async {
        guard let current = suggestion, let key = recordingKey, !isDeciding else { return }
        isDeciding = true
        errorMessage = nil
        let token = generation
        defer { if token == generation { isDeciding = false } }
        do {
            let response = try await service.decide(
                address: nil, expectedRecordingKey: key, candidate: current, state: state)
            guard token == generation, recordingKey == key, response.recordingKey == key else { return }
            hiddenKeys.insert(current.targetKey)
            suggestion = nil
            if !seriesModel.browseCandidates.isEmpty { await seriesModel.browseEarlier() }
        } catch {
            guard token == generation, recordingKey == key else { return }
            errorMessage = "Couldn't save. Try again."
        }
    }

    private func adoptIdentity(_ key: String, token: Int) -> Bool {
        guard token == generation else { return false }
        if let current = recordingKey, current != key {
            invalidateContext()
            active = true
            return false
        }
        recordingKey = key
        return true
    }

    private func invalidateContext() {
        generation += 1
        debounce?.cancel()
        debounce = nil
        active = false
        hiddenKeys = []
        recordingKey = nil
        lastGrowthPoll = nil
        suggestion = nil
        isDeciding = false
        errorMessage = nil
        discoveryMessage = nil
    }
}

/// Links on a saved recording, plus undecided suggestions shown as pending rows.
@MainActor
public final class ScarecrowRecordingLinksModel: ObservableObject {
    /// How long Undo stays offered after a removal.
    public static let undoWindow: Duration = .seconds(8)

    @Published public private(set) var links: [ScarecrowPriorContextLink] = []
    @Published public private(set) var pending: [ScarecrowPriorContextCandidate] = []
    @Published public private(set) var undoable: ScarecrowPriorContextLink?
    @Published public private(set) var busyKeys: Set<String> = []
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var recordingKey: String?
    @Published public private(set) var linksComplete = true

    public let address: String
    public var isSupported: Bool {
        didSet {
            service.isSupported = isSupported
            if oldValue != isSupported { invalidateContext() }
        }
    }
    private let service: ScarecrowPriorContextService
    private let defaults: UserDefaults
    private var undoTask: Task<Void, Never>?
    private var generation = 0
    private var undoableRecordingKey: String?
    private var undoableWasInherited = false
    private var undoReceiptDecidedAt: String?

    public init(address: String, service: ScarecrowPriorContextService, isSupported: Bool,
                defaults: UserDefaults = .standard) {
        self.address = address
        self.service = service
        self.isSupported = isSupported
        self.defaults = defaults
        service.isSupported = isSupported
    }

    public var confirmed: [ScarecrowPriorContextLink] { links.filter { $0.state == .confirmed } }

    public func contextChanged(isSupported: Bool) {
        if self.isSupported == isSupported {
            invalidateContext()
        } else {
            self.isSupported = isSupported
        }
    }

    public func load() async {
        guard isSupported else { return }
        generation += 1
        let token = generation
        errorMessage = nil
        do {
            let listed = try await service.list(address: address)
            guard token == generation, isSupported else { return }
            guard acceptIdentity(listed.recordingKey) else { return }
            links = listed.links
            linksComplete = listed.complete
            let suggestions = ScarecrowPriorContextPreference.isEnabled(defaults)
                ? try await service.suggest(address: address, limit: 3)
                : ScarecrowPriorContextSuggestions(recordingKey: listed.recordingKey, suggestions: [], complete: true)
            guard token == generation, isSupported else { return }
            guard listed.recordingKey == suggestions.recordingKey else {
                invalidateContext()
                return
            }
            pending = suggestions.suggestions
        } catch {
            guard token == generation, isSupported else { return }
            errorMessage = "Couldn't load connected recordings."
        }
    }

    /// Remove a direct or inherited link and offer receipt-bound Undo for `undoWindow`.
    public func remove(_ link: ScarecrowPriorContextLink) async {
        guard let key = recordingKey, begin(link.targetKey) else { return }
        let token = generation
        defer { if token == generation { busyKeys.remove(link.targetKey) } }
        do {
            let response = try await service.remove(
                address: address, expectedRecordingKey: key, targetKey: link.targetKey)
            guard token == generation, recordingKey == key, response.recordingKey == key else { return }
            replace(response.link)
            offerUndo(link, recordingKey: key, expectedDecidedAt: response.link.decidedAt)
            await reloadLinks(token: token, recordingKey: key)
        } catch {
            guard token == generation, recordingKey == key else { return }
            errorMessage = "Couldn't remove the link."
            await reloadLinks(token: token, recordingKey: key, preservingError: errorMessage)
        }
    }

    /// Undo an inherited removal by receipt, or re-confirm a directly removed pair.
    public func undoRemove() async {
        guard let link = undoable, let key = undoableRecordingKey,
              recordingKey == key, begin(link.targetKey) else { return }
        let token = generation
        let wasInherited = undoableWasInherited
        let expectedDecidedAt = undoReceiptDecidedAt
        undoTask?.cancel()
        undoable = nil
        undoableRecordingKey = nil
        undoableWasInherited = false
        undoReceiptDecidedAt = nil
        defer { if token == generation { busyKeys.remove(link.targetKey) } }
        do {
            if wasInherited {
                guard let expectedDecidedAt else { throw ScarecrowBridgeClientError.invalidFrame }
                try await service.undoInheritedRemove(
                    address: address, expectedRecordingKey: key, targetKey: link.targetKey,
                    expectedDecidedAt: expectedDecidedAt)
                guard token == generation, recordingKey == key else { return }
            } else {
                let candidate = ScarecrowPriorContextCandidate(
                    targetKey: link.targetKey, title: link.title, date: link.date, address: link.address)
                let response = try await service.decide(
                    address: address, expectedRecordingKey: key, candidate: candidate, state: .confirmed)
                guard token == generation, recordingKey == key, response.recordingKey == key else { return }
                replace(response.link)
            }
            await reloadLinks(token: token, recordingKey: key)
        } catch {
            guard token == generation, recordingKey == key else { return }
            errorMessage = "Couldn't restore the link."
            await reloadLinks(token: token, recordingKey: key, preservingError: errorMessage)
        }
    }

    public func connect(_ candidate: ScarecrowPriorContextCandidate) async {
        await decidePending(candidate, .confirmed)
    }

    public func notRelated(_ candidate: ScarecrowPriorContextCandidate) async {
        await decidePending(candidate, .denied)
    }

    private func decidePending(_ candidate: ScarecrowPriorContextCandidate,
                               _ state: ScarecrowPriorContextLink.State) async {
        guard let key = recordingKey, begin(candidate.targetKey) else { return }
        let token = generation
        defer { if token == generation { busyKeys.remove(candidate.targetKey) } }
        do {
            let response = try await service.decide(
                address: address, expectedRecordingKey: key, candidate: candidate, state: state)
            guard token == generation, recordingKey == key, response.recordingKey == key else { return }
            replace(response.link)
            pending.removeAll { $0.targetKey == candidate.targetKey }
            await reloadLinks(token: token, recordingKey: key)
        } catch {
            guard token == generation, recordingKey == key else { return }
            errorMessage = "Couldn't save. Try again."
            await reloadLinks(token: token, recordingKey: key, preservingError: errorMessage)
        }
    }

    private func begin(_ key: String) -> Bool {
        guard isSupported, !busyKeys.contains(key) else { return false }
        busyKeys.insert(key)
        errorMessage = nil
        return true
    }

    private func reloadLinks(token: Int, recordingKey expectedKey: String,
                             preservingError: String? = nil) async {
        do {
            let result = try await service.list(address: address)
            guard token == generation, recordingKey == expectedKey, isSupported else { return }
            guard result.recordingKey == expectedKey else {
                invalidateContext()
                return
            }
            links = result.links
            linksComplete = result.complete
            let decidedKeys = Set(result.links.map(\.targetKey))
            pending.removeAll { decidedKeys.contains($0.targetKey) }
            errorMessage = preservingError
        } catch {
            guard token == generation, recordingKey == expectedKey, isSupported else { return }
            errorMessage = preservingError ?? "Couldn't refresh connected recordings."
        }
    }

    private func acceptIdentity(_ key: String) -> Bool {
        if let current = recordingKey, current != key {
            invalidateContext()
            return false
        }
        recordingKey = key
        return true
    }

    private func replace(_ link: ScarecrowPriorContextLink) {
        if let index = links.firstIndex(where: { $0.targetKey == link.targetKey }) {
            links[index] = link
        } else {
            links.append(link)
        }
    }

    private func offerUndo(_ link: ScarecrowPriorContextLink, recordingKey: String,
                           expectedDecidedAt: String) {
        undoTask?.cancel()
        undoable = link
        undoableRecordingKey = recordingKey
        undoableWasInherited = link.inherited
        undoReceiptDecidedAt = expectedDecidedAt
        undoTask = Task { [weak self] in
            try? await Task.sleep(for: Self.undoWindow)
            guard !Task.isCancelled else { return }
            self?.undoable = nil
            self?.undoableRecordingKey = nil
            self?.undoableWasInherited = false
            self?.undoReceiptDecidedAt = nil
        }
    }

    private func invalidateContext() {
        generation += 1
        undoTask?.cancel()
        undoTask = nil
        undoable = nil
        undoableRecordingKey = nil
        undoableWasInherited = false
        undoReceiptDecidedAt = nil
        busyKeys = []
        errorMessage = nil
        recordingKey = nil
        links = []
        pending = []
        linksComplete = true
    }
}
