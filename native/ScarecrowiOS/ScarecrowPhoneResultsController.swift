import Combine
import Foundation
import ScarecrowShared

/// Delivers Mac results to saved recordings through one prioritized retry queue.
@MainActor
public final class ScarecrowPhoneResultsController: ObservableObject {
    @Published public private(set) var snapshots: [String: ScarecrowNearbyResultSnapshot] = [:]
    @Published public private(set) var refreshingSessionIDs: Set<String> = []
    @Published public private(set) var errors: [String: String] = [:]

    private let uploader: any ScarecrowiOSUploadProviding
    private var packageBySessionID: [String: ScarecrowOutboxRecord] = [:]
    private var priorityQueue: [String] = []
    private var queue: [String] = []
    private var queuedSessionIDs: Set<String> = []
    private var inFlightSessionID: String?
    private var retryCounts: [String: Int] = [:]
    private var retryDeadlines: [String: Date] = [:]
    private var retryWakeTask: Task<Void, Never>?
    private var started = false
    private var isConnected: Bool?
    private var isActive = true
    private var isDeliveryPending = false
    private var hasPendingOutboxPackages = false
    private var visibleSessionID: String?
    private var onReconnect: (@MainActor @Sendable () -> Void)?

    private static let retryDelays: [TimeInterval] = [5, 15, 60, 300, 900]
    private static let successfulRefreshInterval: TimeInterval = 300

    public init(uploader: any ScarecrowiOSUploadProviding) {
        self.uploader = uploader
    }

    /// Installs the existing nearby connectivity observer once for this view model.
    public func start(onReconnect: @escaping @MainActor @Sendable () -> Void) async {
        guard !started else { return }
        started = true
        self.onReconnect = onReconnect
        await uploader.observeNearbyConnectivity { [weak self] connected in
            Task { @MainActor [weak self] in
                await self?.connectivityChanged(connected)
            }
        }
    }

    /// Reloads durable results and schedules a low-priority refresh on activation.
    public func activate(deliveryPending: Bool) async {
        let resumedFromBackground = !isActive
        isActive = true
        isDeliveryPending = deliveryPending
        await refreshPackagesAndStoredResults()
        if resumedFromBackground { retryDeadlines.removeAll() }
        enqueueEligiblePackages()
        drainQueue()
    }

    public func deactivate() {
        isActive = false
        retryWakeTask?.cancel()
        retryWakeTask = nil
    }

    /// Loads the saved result before requesting the latest Mac revision.
    public func open(sessionID: String) async {
        visibleSessionID = sessionID
        retryDeadlines[sessionID] = nil
        errors[sessionID] = nil
        do {
            if packageBySessionID[sessionID] == nil {
                try await refreshPackages()
            }
            guard let record = packageBySessionID[sessionID], isEligible(record) else {
                snapshots[sessionID] = nil
                return
            }
            snapshots[sessionID] = try await uploader.storedPhoneResult(sessionID: sessionID)
        } catch {
            errors[sessionID] = error.localizedDescription
            return
        }
        enqueue(sessionID, priority: true)
        drainQueue()
    }

    public func close(sessionID: String) {
        if visibleSessionID == sessionID { visibleSessionID = nil }
        drainQueue()
    }

    /// Gives pending original audio delivery priority over result requests.
    public func setDeliveryPending(_ pending: Bool) {
        isDeliveryPending = pending
        guard !pending else { return }
        Task { [weak self] in
            guard let self else { return }
            await self.refreshPackagesAndStoredResults()
            self.enqueueEligiblePackages()
            self.drainQueue()
        }
    }

    /// Forces one immediate request for the selected recording.
    public func retry(sessionID: String) {
        retryDeadlines[sessionID] = nil
        retryCounts[sessionID] = nil
        errors[sessionID] = nil
        enqueue(sessionID, priority: true)
        drainQueue()
    }

    public func speakerLabel(sessionID: String, entryID: String) -> ScarecrowNearbyResultLabel? {
        snapshots[sessionID]?.content.labels.first { $0.entryID == entryID }
    }

    public func canRequestResult(sessionID: String) -> Bool {
        guard let record = packageBySessionID[sessionID] else { return false }
        return isEligible(record)
    }

    private func connectivityChanged(_ connected: Bool) async {
        let wasConnected = isConnected
        isConnected = connected
        guard connected else { return }
        let didReconnect = wasConnected == false
        if didReconnect { onReconnect?() }
        await refreshPackagesAndStoredResults()
        if didReconnect { retryDeadlines.removeAll() }
        enqueueEligiblePackages()
        drainQueue()
    }

    private func refreshPackagesAndStoredResults() async {
        do {
            try await refreshPackages()
            let eligibleRecords = packageBySessionID.values.filter(isEligible)
            let eligibleSessionIDs = Set(eligibleRecords.map(\.sessionID))
            for sessionID in snapshots.keys.filter({ !eligibleSessionIDs.contains($0) }) {
                snapshots[sessionID] = nil
            }
            for record in eligibleRecords {
                do {
                    if let snapshot = try await uploader.storedPhoneResult(sessionID: record.sessionID) {
                        snapshots[record.sessionID] = snapshot
                    } else {
                        snapshots[record.sessionID] = nil
                    }
                } catch {
                    // A cached result remains visible if a read is interrupted.
                }
            }
        } catch {
            if let visibleSessionID { errors[visibleSessionID] = error.localizedDescription }
        }
    }

    private func refreshPackages() async throws {
        let records = try await uploader.recordingPackages()
        packageBySessionID = Dictionary(uniqueKeysWithValues: records.map { ($0.sessionID, $0) })
        hasPendingOutboxPackages = records.contains { record in
            !record.isMarkedIncomplete &&
                record.failureDisposition != .contentInvalid &&
                [.queued, .failed, .published].contains(record.state)
        }
    }

    private func enqueueEligiblePackages() {
        let records = packageBySessionID.values
            .filter(isEligible)
            .sorted { $0.createdAt < $1.createdAt }
        if let visibleSessionID, records.contains(where: { $0.sessionID == visibleSessionID }) {
            enqueue(visibleSessionID, priority: true)
        }
        for record in records where record.sessionID != visibleSessionID {
            enqueue(record.sessionID, priority: false)
        }
    }

    private func isEligible(_ record: ScarecrowOutboxRecord) -> Bool {
        record.state == .acknowledged &&
            !record.isMarkedIncomplete &&
            record.failureDisposition != .contentInvalid &&
            record.destinationPairID != nil &&
            record.manifestDigest != nil
    }

    private func enqueue(_ sessionID: String, priority: Bool) {
        guard sessionID != inFlightSessionID else { return }
        if queuedSessionIDs.insert(sessionID).inserted {
            if priority { priorityQueue.append(sessionID) } else { queue.append(sessionID) }
        } else if priority, let index = queue.firstIndex(of: sessionID) {
            queue.remove(at: index)
            priorityQueue.append(sessionID)
        }
    }

    private func drainQueue() {
        guard isActive,
              isConnected != false,
              !isDeliveryPending,
              !hasPendingOutboxPackages,
              inFlightSessionID == nil else { return }
        guard let sessionID = nextReadySessionID() else {
            scheduleRetryWake()
            return
        }
        queuedSessionIDs.remove(sessionID)
        inFlightSessionID = sessionID
        refreshingSessionIDs.insert(sessionID)
        Task { [weak self] in
            await self?.performQuery(sessionID: sessionID)
        }
    }

    private func nextReadySessionID() -> String? {
        let now = Date()
        for pending in [priorityQueue, queue] {
            if let sessionID = pending.first(where: { retryDeadlines[$0].map { $0 <= now } ?? true }) {
                removeFromQueues(sessionID)
                return sessionID
            }
        }
        return nil
    }

    private func removeFromQueues(_ sessionID: String) {
        priorityQueue.removeAll { $0 == sessionID }
        queue.removeAll { $0 == sessionID }
    }

    private func performQuery(sessionID: String) async {
        defer {
            refreshingSessionIDs.remove(sessionID)
            inFlightSessionID = nil
            drainQueue()
        }
        do {
            guard let record = packageBySessionID[sessionID], isEligible(record) else {
                errors[sessionID] = ScarecrowNearbyResultError.notFound.localizedDescription
                return
            }
            guard let pairID = record.destinationPairID,
                  let manifestDigest = record.manifestDigest else {
                throw ScarecrowNearbyResultError.notFound
            }
            let snapshot = try await uploader.queryPhoneResult(sessionID: sessionID)
            guard snapshot.content.source.sessionID == sessionID,
                  snapshot.content.source.pairID == pairID,
                  snapshot.content.source.manifestDigest == manifestDigest else {
                throw ScarecrowNearbyResultError.invalidResult("result does not match the original recording")
            }
            snapshots[sessionID] = snapshot
            errors[sessionID] = nil
            retryCounts[sessionID] = nil
            // A successful answer can still be superseded when Mac processing
            // finishes later or a summary is withdrawn. Recheck at low frequency.
            retryDeadlines[sessionID] = Date().addingTimeInterval(Self.successfulRefreshInterval)
        } catch {
            errors[sessionID] = error.localizedDescription
            let index = min(retryCounts[sessionID, default: 0], Self.retryDelays.count - 1)
            retryCounts[sessionID, default: 0] += 1
            retryDeadlines[sessionID] = Date().addingTimeInterval(Self.retryDelays[index])
        }
    }

    private func scheduleRetryWake() {
        retryWakeTask?.cancel()
        guard isActive,
              let deadline = retryDeadlines.values.min() else { return }
        let delay = max(0, deadline.timeIntervalSinceNow)
        retryWakeTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(delay))
            guard !Task.isCancelled, let self else { return }
            let now = Date()
            for sessionID in self.retryDeadlines.keys.filter({
                self.retryDeadlines[$0].map { $0 <= now } ?? false
            }) {
                self.retryDeadlines[sessionID] = nil
                self.enqueue(sessionID, priority: sessionID == self.visibleSessionID)
            }
            self.drainQueue()
        }
    }
}

/// Converts opaque recording-local speaker IDs into readable labels for one transcript.
enum ScarecrowPhoneResultSpeakerDisplay {
    static func localSpeakerNumbers(
        lines: [ScarecrowSavedTranscriptLine],
        labels: [ScarecrowNearbyResultLabel]
    ) -> [String: Int] {
        let labelsByEntryID = Dictionary(uniqueKeysWithValues: labels.map { ($0.entryID, $0.speaker) })
        var numbers: [String: Int] = [:]
        for line in lines {
            guard case .recordingLocal(let id)? = labelsByEntryID[line.id], numbers[id] == nil else { continue }
            numbers[id] = numbers.count + 1
        }
        return numbers
    }

    static func caption(
        for speaker: ScarecrowNearbyResultSpeaker,
        localSpeakerNumbers: [String: Int]
    ) -> String {
        switch speaker {
        case .confirmed(let name): return "\(name) · confirmed"
        case .recordingLocal(let id):
            let number = localSpeakerNumbers[id] ?? localSpeakerNumbers.count + 1
            return "Speaker \(number) · anonymous"
        }
    }
}
