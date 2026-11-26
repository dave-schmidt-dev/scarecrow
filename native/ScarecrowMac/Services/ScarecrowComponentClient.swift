import Foundation

/// Standalone injected seam. No bridge, daemon connection, cache scan, or inference.
/// Probe implementations must return immediately and deliver bounded metadata later.
@MainActor
protocol ScarecrowComponentServing {
    typealias Completion = @MainActor (Result<ScarecrowComponentObservation, Error>) -> Void
    typealias Cancel = @MainActor () -> Void
    func observe(_ role: ScarecrowComponentRole, completion: @escaping Completion) -> Cancel
}

@MainActor
protocol ScarecrowComponentDispatchNotifying {
    func observe(_ role: ScarecrowComponentRole,
                 onDispatch: @escaping @MainActor () -> Void,
                 completion: @escaping ScarecrowComponentServing.Completion)
        -> ScarecrowComponentServing.Cancel
}

@MainActor
final class ScarecrowComponentClient: ScarecrowComponentServing {
    typealias Probe = @MainActor (ScarecrowComponentRole, @escaping Completion) -> Cancel
    private let probe: Probe

    init(probe: @escaping Probe) { self.probe = probe }

    func observe(_ role: ScarecrowComponentRole, completion: @escaping Completion) -> Cancel {
        probe(role, completion)
    }
}

@MainActor
protocol ScarecrowComponentConfigurationProviding {
    var observedConfiguredComponents: [ScarecrowComponentRole: ScarecrowComponentIdentity]? { get }
}

/// Bounded runtime observations over the recorder's existing additive command connection.
@MainActor
final class ScarecrowBridgeComponentObservationClient: ScarecrowComponentServing,
    ScarecrowComponentConfigurationProviding, ScarecrowComponentDispatchNotifying {
    private struct Waiter {
        let id: UUID
        let onDispatch: @MainActor () -> Void
        let completion: Completion
    }

    private final class Batch {
        let id = UUID()
        var waiters: [ScarecrowComponentRole: Waiter] = [:]
        var dispatched = false
        var task: Task<Void, Never>?
    }

    private let transport: (any ScarecrowComponentCommandServing)?
    private let deadline: TimeInterval
    private let maxAge: TimeInterval
    private let clock: () -> Date
    private var batch: Batch?
    private(set) var observedConfiguredComponents: [ScarecrowComponentRole: ScarecrowComponentIdentity]?

    init(bridge: any ScarecrowBridgeServing, deadline: TimeInterval = 1,
         maxAge: TimeInterval = 30, clock: @escaping () -> Date = Date.init) {
        self.transport = bridge as? any ScarecrowComponentCommandServing
        precondition(deadline.isFinite && deadline > 0 && deadline <= 30)
        precondition(maxAge.isFinite && maxAge > 0 && maxAge <= 3600)
        self.deadline = deadline
        self.maxAge = maxAge
        self.clock = clock
    }

    func observe(_ role: ScarecrowComponentRole, completion: @escaping Completion) -> Cancel {
        observe(role, onDispatch: {}, completion: completion)
    }

    func observe(_ role: ScarecrowComponentRole, onDispatch: @escaping @MainActor () -> Void,
                 completion: @escaping Completion) -> Cancel {
        guard transport != nil else {
            completion(.failure(ScarecrowBridgeClientError.unavailable(
                "Recorder does not support component observations.")))
            return {}
        }

        let waiter = Waiter(id: UUID(), onDispatch: onDispatch, completion: completion)
        let current: Batch
        if let batch {
            guard batch.waiters[role] == nil else {
                completion(.failure(ScarecrowBridgeClientError.commandFailed(
                    "A readiness observation for this role is already pending.")))
                return {}
            }
            current = batch
        } else {
            current = Batch()
            batch = current
            current.task = Task { @MainActor [weak self, weak current] in
                // Let the synchronous four-role refresh register every sibling before sending.
                await Task.yield()
                guard let self, let current, self.batch?.id == current.id else { return }
                await self.send(current)
            }
        }
        current.waiters[role] = waiter
        if current.dispatched { onDispatch() }
        return { [weak self] in self?.cancel(role, waiterID: waiter.id, batchID: current.id) }
    }

    private func cancel(_ role: ScarecrowComponentRole, waiterID: UUID, batchID: UUID) {
        guard let current = batch, current.id == batchID,
              let waiter = current.waiters[role], waiter.id == waiterID else { return }
        current.waiters.removeValue(forKey: role)
        waiter.completion(.failure(CancellationError()))
        // Keep one queued or active batch so a quick refresh can rejoin it instead
        // of filling the shared command queue with canceled status requests.
    }

    private func send(_ current: Batch) async {
        guard let transport else {
            finish(current, error: ScarecrowBridgeClientError.unavailable(
                "Recorder does not support component observations."))
            return
        }
        let requestID = UUID().uuidString
        do {
            let (response, generation) = try await ScarecrowComponentCommandGate.send(
                through: transport, name: "component_status", payload: ["deadline": deadline],
                requestID: requestID, timeout: deadline,
                while: { [weak self] in self?.batch?.id == current.id && !current.waiters.isEmpty },
                onAdmitted: { [weak self, weak current] in
                    guard let self, let current, self.batch?.id == current.id else { return }
                    current.dispatched = true
                    for waiter in current.waiters.values { waiter.onDispatch() }
                })
            try Task.checkCancellation()
            guard batch?.id == current.id,
                  response.requestID == requestID,
                  response.command == "component_status" else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            let body = response.payloadDictionary
            guard body["request_id"] as? String == requestID,
                  recordingWireInteger(body["generation"]) == generation else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            guard response.ok else {
                throw ScarecrowBridgeClientError.commandFailed(
                    response.error ?? "Component status request failed.", code: response.errorCode)
            }
            let frame: [String: Any] = [
                "type": "response", "version": ScarecrowBridgeFrameParser.version,
                "request_id": requestID, "command": "component_status", "ok": true,
                "payload": body
            ]
            let data = try JSONSerialization.data(withJSONObject: frame)
            let rows = try ScarecrowComponentWire.rows(from: data, requestID: requestID,
                generation: generation, now: clock(), maxAge: maxAge)
            guard Set(rows.map(\.role)) == Set(ScarecrowComponentRole.allCases) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            observedConfiguredComponents = Dictionary(uniqueKeysWithValues: rows.compactMap { row in
                row.configured.map { (row.role, $0) }
            })
            finish(current, rows: Dictionary(uniqueKeysWithValues: rows.map { ($0.role, $0) }))
        } catch {
            finish(current, error: error)
        }
    }

    private func finish(_ current: Batch, rows: [ScarecrowComponentRole: ScarecrowComponentRow]) {
        guard batch?.id == current.id else { return }
        batch = nil
        current.task = nil
        let waiters = Array(current.waiters)
        current.waiters.removeAll()
        for (role, waiter) in waiters {
            guard let row = rows[role] else {
                waiter.completion(.failure(ScarecrowBridgeClientError.invalidFrame))
                continue
            }
            let observation = row.observation ?? ScarecrowComponentObservation(
                role: role, state: .unknown, observedAt: clock(), source: "component_status")
            waiter.completion(.success(observation))
        }
    }

    private func finish(_ current: Batch, error: Error) {
        guard batch?.id == current.id else { return }
        batch = nil
        current.task = nil
        let waiters = Array(current.waiters.values)
        current.waiters.removeAll()
        waiters.forEach { $0.completion(.failure(error)) }
    }
}

/// Selection transport references assets; only canonical owner receipts prove loading.
@MainActor
protocol ScarecrowGGUFSelectionServing {
    typealias Cancel = ScarecrowComponentServing.Cancel
    typealias Completion = @MainActor (Result<ScarecrowGGUFSelection, Error>) -> Void
    func observeReconnect(_ action: @escaping @MainActor () -> Void) -> Cancel
    func snapshot(completion: @escaping Completion) -> Cancel
    func inspect(path: String,
                 completion: @escaping @MainActor (Result<ScarecrowGGUFAsset, Error>) -> Void) -> Cancel
    func save(asset: ScarecrowGGUFAsset, expectedRevision: Int,
              completion: @escaping Completion) -> Cancel
    /// Verify a candidate through the processing owner before atomically saving it.
    func qualifyAndSave(asset: ScarecrowGGUFAsset, expectedRevision: Int,
                        progress: @escaping @MainActor (String) -> Void,
                        completion: @escaping Completion) -> Cancel
    func clear(expectedRevision: Int, completion: @escaping Completion) -> Cancel
    /// Must dispatch on the injected processing owner, report progress, and persist its receipt.
    func verify(selection: ScarecrowGGUFSelection,
                progress: @escaping @MainActor (String) -> Void,
                completion: @escaping Completion) -> Cancel
}


extension ScarecrowGGUFSelectionServing {
    func qualifyAndSave(asset: ScarecrowGGUFAsset, expectedRevision: Int,
                        progress: @escaping @MainActor (String) -> Void,
                        completion: @escaping Completion) -> Cancel {
        completion(.failure(NSError(domain: "ScarecrowComponent", code: 2,
            userInfo: [NSLocalizedDescriptionKey: "Candidate verification before save is unavailable"])))
        return {}
    }

    func clear(expectedRevision: Int, completion: @escaping Completion) -> Cancel {
        completion(.failure(NSError(domain: "ScarecrowComponent", code: 1,
            userInfo: [NSLocalizedDescriptionKey: "Clearing references is unavailable"])))
        return {}
    }
    func observeReconnect(_ action: @escaping @MainActor () -> Void) -> Cancel { {} }
}
