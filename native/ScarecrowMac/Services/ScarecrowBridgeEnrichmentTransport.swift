import Foundation

public enum ScarecrowEnrichmentTransportEvent: Sendable {
    case connection(ScarecrowBridgeConnectionState, Set<String>, Int)
    case update(ScarecrowEnrichmentUpdate, Int)
}

public struct ScarecrowEnrichmentUpdate: Sendable {
    public let sequence: Int
    public let recordingID: String?
    public let operationID: String?
    public let generation: Int?
    public let status: String?
    public let configuration: ScarecrowEnrichmentConfiguration?
    static func decode(_ object: [String: Any]) throws -> Self {
        guard let sequence = ScarecrowEnrichmentWire.integer(object["sequence"]),
              let payload = object["payload"] as? [String: Any] else { throw ScarecrowBridgeClientError.invalidFrame }
        if payload["kind"] as? String == "configuration" {
            return .init(sequence: sequence, recordingID: nil, operationID: nil, generation: nil,
                         status: nil, configuration: try ScarecrowEnrichmentConfiguration.decode(payload))
        }
        guard let id = ScarecrowEnrichmentWire.identifier(payload["recording_id"]),
              let operation = ScarecrowEnrichmentWire.identifier(payload["operation_id"]),
              let generation = ScarecrowEnrichmentWire.integer(payload["generation"]),
              let status = payload["status"] as? String,
              ["pending", "running", "idle", "incomplete", "cancelled", "unavailable", "reconciling"].contains(status) else { throw ScarecrowBridgeClientError.invalidFrame }
        return .init(sequence: sequence, recordingID: id, operationID: operation,
                     generation: generation, status: status, configuration: nil)
    }
}

@MainActor
final class ScarecrowBridgeEnrichmentTransport {
    static let capability = "recording_enrichment_v1"
    private var listeners: [UUID: @MainActor (ScarecrowEnrichmentTransportEvent) -> Void] = [:]
    private var state: ScarecrowBridgeConnectionState = .disconnected
    private var capabilities: Set<String> = []
    private var epoch = 0
    private var resyncGate = ScarecrowFeatureResyncGate()
    private let now: () -> Date
    init(now: @escaping () -> Date = Date.init) { self.now = now }
    func connection(_ state: ScarecrowBridgeConnectionState, capabilities: Set<String>) {
        self.state = state
        self.capabilities = state == .connected ? capabilities : []
        epoch &+= 1
        publish(.connection(state, self.capabilities, epoch))
    }
    func subscribe(_ handler: @escaping @MainActor (ScarecrowEnrichmentTransportEvent) -> Void) -> ScarecrowBridgeCancellable {
        let id = UUID(); listeners[id] = handler
        handler(.connection(state, capabilities, epoch))
        return ScarecrowBridgeAnyCancellable { [weak self] in
            Task { @MainActor in self?.listeners.removeValue(forKey: id) }
        }
    }
    func consume(_ data: Data) throws -> Bool {
        guard data.count <= 256*1024,
              let object = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              object["type"] as? String == "event", object["event"] as? String == "enrichment" else { return false }
        guard state == .connected, capabilities.contains(Self.capability) else { return true }
        guard let update = try? ScarecrowEnrichmentUpdate.decode(object) else {
            // A malformed update is dropped, not fatal. Republishing the connection
            // state makes each model reload its snapshot, at most once per interval.
            if resyncGate.admit(.enrichment, at: now()) { publish(.connection(state, capabilities, epoch)) }
            return true
        }
        publish(.update(update, epoch))
        return true
    }
    private func publish(_ event: ScarecrowEnrichmentTransportEvent) {
        for callback in Array(listeners.values) { callback(event) }
    }
}
