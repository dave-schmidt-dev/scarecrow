import Foundation

// FEAT-PRIOR-CONTEXT P5/P6: connected earlier recordings.
// Wire shapes follow docs/prior-context-command.md (frozen). The bridge-backed
// service lands with the runtime command (P4); until then the model runs
// against an injected service and stays hidden unless the caller reports the
// capability.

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

/// One decided link on a recording.
public struct ScarecrowPriorContextLink: Codable, Equatable, Identifiable, Sendable {
    public enum State: String, Codable, Sendable { case confirmed, denied, removed }

    public let targetKey: String
    public let state: State
    public let title: String
    public let date: String
    public let address: String
    public let available: Bool

    public var id: String { targetKey }

    public init(targetKey: String, state: State, title: String, date: String,
                address: String, available: Bool = true) {
        self.targetKey = targetKey
        self.state = state
        self.title = title
        self.date = date
        self.address = address
        self.available = available
    }

    enum CodingKeys: String, CodingKey {
        case state, title, date, address, available
        case targetKey = "target_key"
    }
}

/// The four `prior_context` actions. `address == nil` means the recording being captured.
@MainActor
public protocol ScarecrowPriorContextService: AnyObject {
    func suggest(address: String?, limit: Int) async throws -> [ScarecrowPriorContextCandidate]
    func decide(address: String?, candidate: ScarecrowPriorContextCandidate,
                state: ScarecrowPriorContextLink.State) async throws -> ScarecrowPriorContextLink
    func list(address: String?) async throws -> [ScarecrowPriorContextLink]
    func remove(address: String?, targetKey: String) async throws -> ScarecrowPriorContextLink
}

/// The "Suggest connected recordings" preference (default on).
public enum ScarecrowPriorContextPreference {
    public static let key = "scarecrow.priorContext.suggest"

    public static func isEnabled(_ defaults: UserDefaults) -> Bool {
        defaults.object(forKey: key) as? Bool ?? true
    }
}

/// Drives the passive capture suggestion: one candidate at a time, never modal.
///
/// Closing decides nothing and only hides that candidate for this capture;
/// Not related persists a denial; Connect persists a confirmed link.
@MainActor
public final class ScarecrowPriorContextModel: ObservableObject {
    /// Wait after a Name, Context or Participants save before asking.
    public static let saveDebounce: Duration = .seconds(2)
    /// Minimum spacing of transcript-growth polls.
    public static let growthInterval: TimeInterval = 60

    @Published public private(set) var suggestion: ScarecrowPriorContextCandidate?
    @Published public private(set) var isDeciding = false
    @Published public private(set) var errorMessage: String?

    public var isSupported: Bool { didSet { if !isSupported { reset() } } }
    private let service: ScarecrowPriorContextService
    private let defaults: UserDefaults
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
    }

    var isEnabled: Bool { isSupported && ScarecrowPriorContextPreference.isEnabled(defaults) }

    /// A capture started: earlier closes no longer apply.
    public func captureStarted() {
        reset()
        active = true
    }

    /// The capture ended: the overlay goes away; undecided candidates surface on the recording.
    public func captureEnded() { reset() }

    /// Name, Context or Participants was saved: ask again after the debounce.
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

    func refresh(token: Int) async {
        guard active, isEnabled, suggestion == nil, !isDeciding, token == generation else { return }
        let found: [ScarecrowPriorContextCandidate]
        do {
            found = try await service.suggest(address: nil, limit: 3)
        } catch {
            return  // a missed poll is retried on the next save or growth tick
        }
        guard active, token == generation, suggestion == nil else { return }
        suggestion = found.first { !hiddenKeys.contains($0.targetKey) }
    }

    private func decide(_ state: ScarecrowPriorContextLink.State) async {
        guard let current = suggestion, !isDeciding else { return }
        isDeciding = true
        errorMessage = nil
        let token = generation
        defer { if token == generation { isDeciding = false } }
        do {
            _ = try await service.decide(address: nil, candidate: current, state: state)
            guard token == generation else { return }
            hiddenKeys.insert(current.targetKey)
            suggestion = nil
        } catch {
            guard token == generation else { return }
            errorMessage = "Couldn't save. Try again."
        }
    }

    private func reset() {
        generation += 1
        debounce?.cancel()
        debounce = nil
        active = false
        hiddenKeys = []
        lastGrowthPoll = nil
        suggestion = nil
        isDeciding = false
        errorMessage = nil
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

    public let address: String
    public var isSupported: Bool
    private let service: ScarecrowPriorContextService
    private let defaults: UserDefaults
    private var undoTask: Task<Void, Never>?

    public init(address: String, service: ScarecrowPriorContextService, isSupported: Bool,
                defaults: UserDefaults = .standard) {
        self.address = address
        self.service = service
        self.isSupported = isSupported
        self.defaults = defaults
    }

    public var confirmed: [ScarecrowPriorContextLink] { links.filter { $0.state == .confirmed } }

    public func load() async {
        guard isSupported else { return }
        do {
            links = try await service.list(address: address)
            pending = ScarecrowPriorContextPreference.isEnabled(defaults)
                ? try await service.suggest(address: address, limit: 3) : []
            errorMessage = nil
        } catch {
            errorMessage = "Couldn't load connected recordings."
        }
    }

    /// Remove a link (a denial for this pair) and offer Undo for `undoWindow`.
    public func remove(_ link: ScarecrowPriorContextLink) async {
        guard begin(link.targetKey) else { return }
        defer { busyKeys.remove(link.targetKey) }
        do {
            let removed = try await service.remove(address: address, targetKey: link.targetKey)
            replace(removed)
            offerUndo(link)
        } catch {
            errorMessage = "Couldn't remove the link."
        }
    }

    /// Undo a removal by confirming the pair again.
    public func undoRemove() async {
        guard let link = undoable, begin(link.targetKey) else { return }
        undoTask?.cancel()
        undoable = nil
        defer { busyKeys.remove(link.targetKey) }
        do {
            let candidate = ScarecrowPriorContextCandidate(
                targetKey: link.targetKey, title: link.title, date: link.date, address: link.address)
            replace(try await service.decide(address: address, candidate: candidate, state: .confirmed))
        } catch {
            errorMessage = "Couldn't restore the link."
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
        guard begin(candidate.targetKey) else { return }
        defer { busyKeys.remove(candidate.targetKey) }
        do {
            replace(try await service.decide(address: address, candidate: candidate, state: state))
            pending.removeAll { $0.targetKey == candidate.targetKey }
        } catch {
            errorMessage = "Couldn't save. Try again."
        }
    }

    private func begin(_ key: String) -> Bool {
        guard isSupported, !busyKeys.contains(key) else { return false }
        busyKeys.insert(key)
        errorMessage = nil
        return true
    }

    private func replace(_ link: ScarecrowPriorContextLink) {
        if let index = links.firstIndex(where: { $0.targetKey == link.targetKey }) {
            links[index] = link
        } else {
            links.append(link)
        }
    }

    private func offerUndo(_ link: ScarecrowPriorContextLink) {
        undoTask?.cancel()
        undoable = link
        undoTask = Task { [weak self] in
            try? await Task.sleep(for: Self.undoWindow)
            guard !Task.isCancelled else { return }
            self?.undoable = nil
        }
    }
}
