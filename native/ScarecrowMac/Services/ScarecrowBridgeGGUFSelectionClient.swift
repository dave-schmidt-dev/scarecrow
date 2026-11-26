import Foundation
import CoreFoundation

/// Additive command seam: never replaces the recorder's event/state callbacks.
@MainActor
public protocol ScarecrowComponentCommandServing: AnyObject {
    func sendComponentCommand(name: String, payload: [String: Any], requestID: String,
                              timeout: TimeInterval) async throws -> ScarecrowRecordingDocumentResponse
    func subscribeComponentConnectionStates(
        _ handler: @escaping @MainActor (ScarecrowBridgeConnectionState) -> Void
    ) -> ScarecrowBridgeCancellable
}

/// One process-wide sequence binds all component commands to the backend generation.
@MainActor
enum ScarecrowComponentCommandGeneration {
    private static var value = Int(Date().timeIntervalSince1970 * 1000)
    private static let limit = 9_007_199_254_740_992

    static func next() throws -> Int {
        guard value >= 0, value < limit - 1 else { throw ScarecrowBridgeClientError.invalidFrame }
        value += 1
        return value
    }
}

/// Serializes backend component operations because each accepted command advances one shared authority token.
@MainActor
enum ScarecrowComponentCommandGate {
    static let maximumPendingPerTransport = 4
    private static var tails: [ObjectIdentifier: Task<Void, Never>] = [:]
    private static var tailIDs: [ObjectIdentifier: UUID] = [:]
    private static var pendingCounts: [ObjectIdentifier: Int] = [:]

    static func pendingCount(through transport: any ScarecrowComponentCommandServing) -> Int {
        pendingCounts[ObjectIdentifier(transport), default: 0]
    }

    static func send(through transport: any ScarecrowComponentCommandServing,
                     name: String, payload: [String: Any], requestID: String, timeout: TimeInterval,
                     while shouldSend: @escaping @MainActor () -> Bool,
                     onAdmitted: @escaping @MainActor () -> Void = {})
        async throws -> (response: ScarecrowRecordingDocumentResponse, generation: Int) {
        let key = ObjectIdentifier(transport)
        guard pendingCounts[key, default: 0] < maximumPendingPerTransport else {
            throw ScarecrowBridgeClientError.commandFailed(
                "The component command queue is full. Retry after a pending request finishes.",
                code: "component_busy")
        }
        pendingCounts[key, default: 0] += 1
        let previous = tails[key]
        let operation = Task { @MainActor in
            await previous?.value
            defer { Self.release(key) }
            guard shouldSend() else { throw CancellationError() }
            var commandPayload = payload
            let generation = try ScarecrowComponentCommandGeneration.next()
            commandPayload["generation"] = generation
            onAdmitted()
            let response = try await transport.sendComponentCommand(
                name: name, payload: commandPayload, requestID: requestID, timeout: timeout)
            return (response, generation)
        }
        let tailID = UUID()
        tailIDs[key] = tailID
        tails[key] = Task { @MainActor in
            _ = try? await operation.value
            guard tailIDs[key] == tailID else { return }
            tailIDs.removeValue(forKey: key)
            tails.removeValue(forKey: key)
        }
        return try await operation.value
    }

    private static func release(_ key: ObjectIdentifier) {
        let remaining = max(0, pendingCounts[key, default: 1] - 1)
        if remaining == 0 { pendingCounts.removeValue(forKey: key) }
        else { pendingCounts[key] = remaining }
    }
}


/// Production reference settings over the recorder's existing command socket.
@MainActor
final class ScarecrowBridgeGGUFSelectionClient: ScarecrowGGUFSelectionServing {
    private let transport: (any ScarecrowComponentCommandServing)?
    private let deadline: TimeInterval
    private var active: UUID?

    init(bridge: any ScarecrowBridgeServing, deadline: TimeInterval = 29) {
        self.transport = bridge as? any ScarecrowComponentCommandServing
        self.deadline = deadline
        precondition(deadline.isFinite && deadline > 0 && deadline <= 30)
    }

    func observeReconnect(_ action: @escaping @MainActor () -> Void) -> Cancel {
        guard let transport else { return {} }
        let subscription = transport.subscribeComponentConnectionStates { state in
            if case .connected = state { action() }
        }
        return { subscription.cancel() }
    }

    func snapshot(completion: @escaping Completion) -> Cancel {
        request("component_settings", payload: [:], decode: ScarecrowGGUFSelectionWire.selection,
                completion: completion)
    }

    func inspect(path: String, completion: @escaping @MainActor (Result<ScarecrowGGUFAsset, Error>) -> Void) -> Cancel {
        guard Self.validPath(path) else {
            completion(.failure(ScarecrowBridgeClientError.commandFailed("Choose an absolute GGUF path of at most 4096 bytes.")))
            return {}
        }
        return request("component_inspect", payload: ["path": path], decode: { payload in
            guard ScarecrowGGUFSelectionWire.boolean(payload["load_verified"]) == false else { throw ScarecrowBridgeClientError.invalidFrame }
            return try ScarecrowGGUFSelectionWire.asset(payload["asset"])
        }, completion: completion)
    }

    func save(asset: ScarecrowGGUFAsset, expectedRevision: Int, completion: @escaping Completion) -> Cancel {
        select(asset: asset, revision: expectedRevision, verify: false, completion: completion)
    }

    func qualifyAndSave(asset: ScarecrowGGUFAsset, expectedRevision: Int,
                        progress: @escaping @MainActor (String) -> Void,
                        completion: @escaping Completion) -> Cancel {
        progress("Verifying candidate with the processing owner before saving")
        return select(asset: asset, revision: expectedRevision, verify: true, completion: completion)
    }

    func clear(expectedRevision: Int, completion: @escaping Completion) -> Cancel {
        guard expectedRevision >= 0, expectedRevision < 9_007_199_254_740_992 else {
            completion(.failure(ScarecrowBridgeClientError.invalidFrame)); return {}
        }
        return request("component_clear", payload: ["expected_revision": expectedRevision], decode: { payload in
            let result = try ScarecrowGGUFSelectionWire.selection(payload)
            guard result.asset == nil, result.receipt == nil, !result.invalidated,
                  result.revision >= expectedRevision else { throw ScarecrowBridgeClientError.invalidFrame }
            return result
        }, completion: completion)
    }

    func verify(selection: ScarecrowGGUFSelection, progress: @escaping @MainActor (String) -> Void,
                completion: @escaping Completion) -> Cancel {
        guard selection.isValid, !selection.invalidated, let asset = selection.asset else {
            completion(.failure(ScarecrowBridgeClientError.invalidFrame)); return {}
        }
        progress("Requesting canonical processing owner verification")
        return select(asset: asset, revision: selection.revision, verify: true, completion: completion)
    }

    private func select(asset: ScarecrowGGUFAsset, revision: Int, verify: Bool,
                        completion: @escaping Completion) -> Cancel {
        guard asset.isValid, Self.validPath(asset.path), revision >= 0, revision < 9_007_199_254_740_992 else {
            completion(.failure(ScarecrowBridgeClientError.invalidFrame)); return {}
        }
        return request("component_select", payload: ["path": asset.path, "expected_revision": revision,
                       "expected_sha256": asset.sha256, "verify": verify], decode: { payload in
            let result = try ScarecrowGGUFSelectionWire.selection(payload)
            // The settings owner leaves the revision unchanged for an idempotent selection.
            guard result.asset?.sha256 == asset.sha256, result.revision >= revision,
                  !result.invalidated, !verify || result.loadVerified else { throw ScarecrowBridgeClientError.invalidFrame }
            return result
        }, completion: completion)
    }

    private static func validPath(_ value: String) -> Bool {
        value.hasPrefix("/") && value.utf8.count <= 4096 && !value.contains("\0")
    }

    private func request<T: Sendable>(_ command: String, payload: [String: Any],
                                     decode: @escaping @MainActor ([String: Any]) throws -> T,
                                     completion: @escaping @MainActor (Result<T, Error>) -> Void) -> Cancel {
        guard active == nil else {
            completion(.failure(ScarecrowBridgeClientError.commandFailed("A component request is still pending."))); return {}
        }
        guard let transport else {
            completion(.failure(ScarecrowBridgeClientError.commandFailed("Recorder does not support component settings."))); return {}
        }
        let ticket = UUID()
        active = ticket
        let requestID = UUID().uuidString
        var request = payload
        request["deadline"] = deadline
        let timeout = deadline
        Task { @MainActor [weak self] in
            let result: Result<T, Error>
            do {
                let (response, generation) = try await ScarecrowComponentCommandGate.send(
                    through: transport, name: command, payload: request, requestID: requestID,
                    timeout: timeout, while: { [weak self] in self?.active == ticket })
                try Task.checkCancellation()
                let body = response.payloadDictionary
                guard response.requestID == requestID, response.command == command,
                      body["request_id"] as? String == requestID,
                      recordingWireInteger(body["generation"]) == generation else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                guard response.ok else {
                    let message = command == "component_select" && payload["verify"] as? Bool == true
                        && response.errorCode == "invalid_command"
                        ? "Processing owner verification is unavailable or failed; no load receipt was produced."
                        : "Component request \(response.errorCode ?? "failed"). Reload before retrying."
                    throw ScarecrowBridgeClientError.commandFailed(message)
                }
                result = .success(try decode(body))
            } catch { result = .failure(error) }
            guard let self, self.active == ticket else { return }
            self.active = nil
            completion(result)
        }
        return { [weak self] in
            if self?.active == ticket {
                self?.active = nil
                completion(.failure(CancellationError()))
            }
        }
    }
}

/// Strict decoding of the coordinator's Asset/Selection dataclasses.
enum ScarecrowGGUFSelectionWire {
    static func asset(_ value: Any?) throws -> ScarecrowGGUFAsset {
        guard let raw = value as? [String: Any], let path = raw["path"] as? String,
              let sha = raw["sha256"] as? String, let size = recordingWireInteger(raw["size"]),
              size > 0, size <= 64 * 1024 * 1024 * 1024,
              let metadata = raw["metadata"] as? [String: Any],
              let architecture = metadata["architecture"] as? String,
              let tensors = recordingWireInteger(metadata["tensor_count"]), tensors >= 0 else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        var quantization: String?
        if let value = metadata["quantization"], !(value is NSNull) {
            guard let number = recordingWireInteger(value), number >= 0 else { throw ScarecrowBridgeClientError.invalidFrame }
            quantization = String(number)
        }
        let result = ScarecrowGGUFAsset(path: path, sha256: sha, sizeBytes: Int64(size),
            architecture: architecture, name: try optionalString(metadata["name"]),
            quantization: quantization, license: try optionalString(metadata["license"]))
        guard result.isValid, path.utf8.count <= 4096, !path.contains("\0") else { throw ScarecrowBridgeClientError.invalidFrame }
        return result
    }

    static func selection(_ payload: [String: Any]) throws -> ScarecrowGGUFSelection {
        guard let raw = payload["selection"] as? [String: Any],
              let revision = recordingWireInteger(raw["revision"]),
              let invalidated = boolean(raw["invalidated"]),
              let loadVerified = boolean(payload["load_verified"]),
              payload["applies_to"] as? String == "next_summary_admission" else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let selected: ScarecrowGGUFAsset? = raw["asset"] is NSNull ? nil : try asset(raw["asset"])
        var receipt: ScarecrowGGUFLoadReceipt?
        if !(raw["receipt"] is NSNull) {
            guard let value = raw["receipt"] as? [String: Any],
                  let owner = value["owner_id"] as? String, let sha = value["asset_sha256"] as? String,
                  let runtime = value["runtime"] as? String, let synthetic = boolean(value["synthetic"]) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            receipt = .init(ownerID: owner, assetSHA256: sha, runtime: runtime, synthetic: synthetic)
        }
        let result = ScarecrowGGUFSelection(revision: revision, asset: selected, receipt: receipt, invalidated: invalidated)
        guard result.isValid, result.loadVerified == loadVerified else { throw ScarecrowBridgeClientError.invalidFrame }
        return result
    }

    static func boolean(_ value: Any?) -> Bool? {
        guard let number = value as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else { return nil }
        return number.boolValue
    }

    private static func optionalString(_ value: Any?) throws -> String? {
        guard let value, !(value is NSNull) else { return nil }
        guard let string = value as? String, string.count <= 512 else { throw ScarecrowBridgeClientError.invalidFrame }
        return string
    }
}
