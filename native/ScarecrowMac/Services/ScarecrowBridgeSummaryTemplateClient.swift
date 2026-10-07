import Foundation

/// Revision-guarded summary template state as reported by the recorder.
struct ScarecrowSummaryTemplateState: Equatable, Sendable {
    enum Status: Equatable, Sendable {
        case unchanged, saved, stale
        /// Validation code from the recorder's template validator.
        case rejected(String)
    }

    let status: Status
    let revision: Int
    /// `nil` selects the built-in template.
    let template: String?
}

@MainActor
protocol ScarecrowSummaryTemplateServing {
    typealias Completion = @MainActor (Result<ScarecrowSummaryTemplateState, Error>) -> Void
    func load(completion: @escaping Completion)
    func save(template: String?, expectedRevision: Int, completion: @escaping Completion)
}

/// Template read/save over the existing `component_settings` command.
@MainActor
final class ScarecrowBridgeSummaryTemplateClient: ScarecrowSummaryTemplateServing {
    private let transport: (any ScarecrowComponentCommandServing)?
    private let deadline: TimeInterval
    private var active: UUID?

    init(bridge: any ScarecrowBridgeServing, deadline: TimeInterval = 29) {
        transport = bridge as? any ScarecrowComponentCommandServing
        self.deadline = deadline
    }

    func load(completion: @escaping Completion) {
        send(["template_action": "read"], completion: completion)
    }

    func save(template: String?, expectedRevision: Int, completion: @escaping Completion) {
        guard expectedRevision >= 0, expectedRevision < 9_007_199_254_740_992,
              (template?.utf8.count ?? 0) <= 32_768 else {
            completion(.failure(ScarecrowBridgeClientError.invalidFrame)); return
        }
        send(["template_action": "save", "template": template as Any? ?? NSNull(),
              "expected_template_revision": expectedRevision], completion: completion)
    }

    private func send(_ payload: [String: Any], completion: @escaping Completion) {
        guard active == nil, let transport else {
            completion(.failure(ScarecrowBridgeClientError.commandFailed(
                "Summary template settings are unavailable.")))
            return
        }
        let ticket = UUID()
        active = ticket
        let requestID = UUID().uuidString
        var request = payload
        request["deadline"] = deadline
        let timeout = deadline
        Task { @MainActor [weak self] in
            let result: Result<ScarecrowSummaryTemplateState, Error>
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
                        "Template request \(response.errorCode ?? "failed"). Reload before retrying.")
                }
                result = .success(try Self.decode(body))
            } catch { result = .failure(error) }
            guard let self, self.active == ticket else { return }
            self.active = nil
            completion(result)
        }
    }

    static func decode(_ body: [String: Any]) throws -> ScarecrowSummaryTemplateState {
        guard let value = body["summary_template"] as? [String: Any],
              let name = value["status"] as? String,
              let revision = recordingWireInteger(value["revision"]), revision >= 0 else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let template: String?
        if let raw = value["template"], !(raw is NSNull) {
            guard let text = raw as? String, text.utf8.count <= 32_768 else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            template = text
        } else { template = nil }
        let status: ScarecrowSummaryTemplateState.Status
        switch name {
        case "unchanged": status = .unchanged
        case "saved": status = .saved
        case "stale": status = .stale
        case "rejected":
            guard let code = value["code"] as? String, code.hasPrefix("template_"), code.count <= 64 else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            status = .rejected(code)
        default: throw ScarecrowBridgeClientError.invalidFrame
        }
        return .init(status: status, revision: revision, template: template)
    }
}
