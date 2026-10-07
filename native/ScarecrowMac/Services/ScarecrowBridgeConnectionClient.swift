import Foundation

/// An owner-configured loopback model service. Never carries credentials.
struct ScarecrowModelConnection: Equatable, Sendable {
    enum Adapter: String, CaseIterable, Sendable { case ollama, lmstudio }
    var adapter: Adapter
    /// Literal loopback origin; empty selects the adapter's default port.
    var endpoint: String
    var model: String
}

/// Discovery values as reported; `nil` means the service did not say.
struct ScarecrowServiceModel: Equatable, Sendable {
    let name: String
    let loaded: Bool?
    let contextLength: Int?
    let maxContextLength: Int?
}

struct ScarecrowServiceProbe: Equatable, Sendable {
    let origin: String
    let version: String?
    let models: [ScarecrowServiceModel]
    let truncated: Bool
    let unsupported: [String]
}

struct ScarecrowModelConnectionState: Equatable, Sendable {
    enum Status: Equatable, Sendable {
        case unchanged, saved, stale, probed
        /// A stable recorder failure code (for example `service_unavailable`).
        case failed(String)
    }
    let status: Status
    let revision: Int
    /// `nil` selects the embedded default.
    let saved: ScarecrowModelConnection?
    let probe: ScarecrowServiceProbe?
}

@MainActor
protocol ScarecrowModelConnectionServing {
    typealias Completion = @MainActor (Result<ScarecrowModelConnectionState, Error>) -> Void
    func load(completion: @escaping Completion)
    func save(_ connection: ScarecrowModelConnection?, expectedRevision: Int, completion: @escaping Completion)
    func probe(_ connection: ScarecrowModelConnection, completion: @escaping Completion)
}

/// Connection read/save/probe over the existing `component_settings` command.
@MainActor
final class ScarecrowBridgeModelConnectionClient: ScarecrowModelConnectionServing {
    private let transport: (any ScarecrowComponentCommandServing)?
    private let deadline: TimeInterval
    private var active: UUID?

    init(bridge: any ScarecrowBridgeServing, deadline: TimeInterval = 8) {
        transport = bridge as? any ScarecrowComponentCommandServing
        self.deadline = deadline
    }

    func load(completion: @escaping Completion) {
        send(["connection_action": "read"], completion: completion)
    }

    func save(_ connection: ScarecrowModelConnection?, expectedRevision: Int, completion: @escaping Completion) {
        guard expectedRevision >= 0, expectedRevision < 9_007_199_254_740_992 else {
            completion(.failure(ScarecrowBridgeClientError.invalidFrame)); return
        }
        send(["connection_action": "save", "connection": connection.map(Self.wire) as Any? ?? NSNull(),
              "expected_connection_revision": expectedRevision], completion: completion)
    }

    func probe(_ connection: ScarecrowModelConnection, completion: @escaping Completion) {
        send(["connection_action": "probe", "connection": Self.wire(connection)], completion: completion)
    }

    static func wire(_ connection: ScarecrowModelConnection) -> [String: Any] {
        var value: [String: Any] = ["adapter": connection.adapter.rawValue, "model": connection.model]
        if !connection.endpoint.isEmpty { value["endpoint"] = connection.endpoint }
        return value
    }

    private func send(_ payload: [String: Any], completion: @escaping Completion) {
        guard active == nil, let transport else {
            completion(.failure(ScarecrowBridgeClientError.commandFailed(
                "Local model service settings are unavailable.")))
            return
        }
        let ticket = UUID()
        active = ticket
        let requestID = UUID().uuidString
        var request = payload
        request["deadline"] = deadline
        let timeout = deadline
        Task { @MainActor [weak self] in
            let result: Result<ScarecrowModelConnectionState, Error>
            do {
                let (response, generation) = try await ScarecrowComponentCommandGate.send(
                    through: transport, name: "component_settings", payload: request,
                    requestID: requestID, timeout: timeout, while: { [weak self] in self?.active == ticket })
                let body = response.payloadDictionary
                guard response.requestID == requestID, response.command == "component_settings",
                      body["request_id"] as? String == requestID,
                      recordingWireInteger(body["generation"]) == generation else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                guard response.ok else {
                    throw ScarecrowBridgeClientError.commandFailed(
                        "Connection request \(response.errorCode ?? "failed"). Reload before retrying.")
                }
                result = .success(try Self.decode(body))
            } catch { result = .failure(error) }
            guard let self, self.active == ticket else { return }
            self.active = nil
            completion(result)
        }
    }

    static func decode(_ body: [String: Any]) throws -> ScarecrowModelConnectionState {
        guard let value = body["service_connection"] as? [String: Any],
              let name = value["status"] as? String,
              let revision = recordingWireInteger(value["revision"]), revision >= 0 else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let status: ScarecrowModelConnectionState.Status
        switch name {
        case "unchanged": status = .unchanged
        case "saved": status = .saved
        case "stale": status = .stale
        case "probed": status = .probed
        case "failed":
            guard let code = value["code"] as? String, !code.isEmpty, code.count <= 64 else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            status = .failed(code)
        default: throw ScarecrowBridgeClientError.invalidFrame
        }
        var saved: ScarecrowModelConnection?
        if let raw = value["connection"], !(raw is NSNull) {
            guard let fields = raw as? [String: Any], let saved0 = try? connection(fields) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            saved = saved0
        }
        var probe: ScarecrowServiceProbe?
        if let raw = value["probe"], !(raw is NSNull) {
            guard let fields = raw as? [String: Any] else { throw ScarecrowBridgeClientError.invalidFrame }
            probe = try decodeProbe(fields)
        }
        return .init(status: status, revision: revision, saved: saved, probe: probe)
    }

    private static func connection(_ fields: [String: Any]) throws -> ScarecrowModelConnection {
        guard let raw = fields["adapter"] as? String, let adapter = ScarecrowModelConnection.Adapter(rawValue: raw),
              let endpoint = fields["endpoint"] as? String, endpoint.utf8.count <= 256,
              let model = fields["model"] as? String, model.utf8.count <= 512 else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return .init(adapter: adapter, endpoint: endpoint, model: model)
    }

    private static func decodeProbe(_ fields: [String: Any]) throws -> ScarecrowServiceProbe {
        guard let origin = fields["origin"] as? String, origin.utf8.count <= 256,
              let models = fields["models"] as? [[String: Any]], models.count <= 256,
              let truncated = fields["truncated"] as? Bool,
              let unsupported = fields["unsupported"] as? [String], unsupported.count <= 32 else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let version = fields["version"] as? String
        let decoded: [ScarecrowServiceModel] = try models.map {
            guard let name = $0["name"] as? String, !name.isEmpty, name.utf8.count <= 512 else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            return .init(name: name, loaded: $0["loaded"] as? Bool,
                         contextLength: recordingWireInteger($0["context_length"]),
                         maxContextLength: recordingWireInteger($0["max_context_length"]))
        }
        return .init(origin: origin, version: version, models: decoded, truncated: truncated,
                     unsupported: unsupported)
    }
}
