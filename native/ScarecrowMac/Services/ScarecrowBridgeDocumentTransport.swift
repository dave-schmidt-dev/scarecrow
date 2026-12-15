import Foundation

@MainActor
public final class ScarecrowBridgeDocumentResponseAwaiter {
    private struct Pending {
        let command: String?
        let continuation: CheckedContinuation<ScarecrowRecordingDocumentResponse, Error>
        let timeoutTask: Task<Void, Never>
    }
    private var pending: [String: Pending] = [:]

    public init() {}

    public func wait(
        requestID: String,
        command: String? = nil,
        timeout: TimeInterval,
        send: () throws -> Void
    ) async throws -> ScarecrowRecordingDocumentResponse {
        try Task.checkCancellation()
        return try await withTaskCancellationHandler(operation: {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<ScarecrowRecordingDocumentResponse, Error>) in
            guard pending[requestID] == nil else {
                continuation.resume(throwing: ScarecrowBridgeClientError.commandFailed(
                    "A response for this request is already pending."))
                return
            }
            let timeoutTask = Task { [weak self] in
                try? await Task.sleep(for: .seconds(max(0.01, timeout)))
                guard !Task.isCancelled else { return }
                self?.fail(requestID: requestID, error: ScarecrowBridgeClientError.unavailable("Recorder document response timed out; mutation outcome is unknown."))
            }
            pending[requestID] = .init(command: command, continuation: continuation, timeoutTask: timeoutTask)
            do { try send() }
            catch { fail(requestID: requestID, error: error) }
        }
        }, onCancel: {
            Task { @MainActor [weak self] in
                self?.fail(requestID: requestID, error: CancellationError())
            }
        })
    }

    @discardableResult
    public func resolve(_ response: ScarecrowRecordingDocumentResponse) -> Bool {
        guard let item = pending[response.requestID], item.command == nil || item.command == response.command else { return false }
        pending.removeValue(forKey: response.requestID)
        item.timeoutTask.cancel()
        item.continuation.resume(returning: response)
        return true
    }

    public func failAll(_ error: Error) {
        let items = pending.values
        pending.removeAll()
        for item in items {
            item.timeoutTask.cancel()
            item.continuation.resume(throwing: error)
        }
    }

    private func fail(requestID: String, error: Error) {
        guard let item = pending.removeValue(forKey: requestID) else { return }
        item.timeoutTask.cancel()
        item.continuation.resume(throwing: error)
    }
}


/// Shares the bridge's existing response awaiter and negotiated socket, with additive listeners.
@MainActor
final class ScarecrowBridgeComponentTransportState {
    static let commands: Set<String> = ["component_status", "component_settings", "component_inspect", "component_select", "component_clear"]
    let awaiter = ScarecrowBridgeDocumentResponseAwaiter()
    private var capability: Bool?
    private var transcriptionCapability: Bool?
    private var listeners: [UUID: @MainActor (ScarecrowBridgeConnectionState) -> Void] = [:]
    private var state: ScarecrowBridgeConnectionState = .disconnected

    func negotiated(_ capabilities: Set<String>) {
        capability = capabilities.contains("component_settings_v1")
        transcriptionCapability = capabilities.contains("transcription_model_v1")
    }
    func reset() {
        capability = nil
        transcriptionCapability = nil
        awaiter.failAll(ScarecrowBridgeClientError.unavailable("Component connection ended before confirmation. Reload before retrying."))
    }
    func publish(_ value: ScarecrowBridgeConnectionState) {
        state = value
        for callback in Array(listeners.values) { callback(value) }
    }
    func subscribe(_ handler: @escaping @MainActor (ScarecrowBridgeConnectionState) -> Void) -> ScarecrowBridgeCancellable {
        let id = UUID()
        listeners[id] = handler
        handler(state)
        return ScarecrowBridgeAnyCancellable { [weak self] in
            Task { @MainActor in self?.listeners.removeValue(forKey: id) }
        }
    }
    func send(name: String, payload: [String: Any], requestID: String,
              timeout: TimeInterval, write: (Data) throws -> Void) async throws -> ScarecrowRecordingDocumentResponse {
        guard capability != nil else { throw ScarecrowBridgeClientError.unavailable("Recorder capabilities are not confirmed.") }
        guard capability == true else { throw ScarecrowBridgeClientError.commandFailed("Recorder does not support component settings.") }
        if payload["transcription_action"] != nil, transcriptionCapability != true {
            throw ScarecrowBridgeClientError.commandFailed("Speech worker update required", code: "update_worker")
        }
        guard Self.commands.contains(name), timeout.isFinite, timeout > 0, timeout <= 30 else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let frame = try ScarecrowBridgeFrameParser.documentCommand(name, payload: payload, requestID: requestID)
        guard frame.count <= 65_536 else { throw ScarecrowBridgeClientError.invalidFrame }
        return try await awaiter.wait(requestID: requestID, command: name, timeout: timeout) { try write(frame) }
    }
}
