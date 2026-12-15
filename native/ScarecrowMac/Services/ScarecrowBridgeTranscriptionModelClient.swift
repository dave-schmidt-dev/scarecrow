import Foundation

enum ScarecrowTranscriptionModelChoice: String, CaseIterable, Identifiable, Sendable {
    case parakeet11B = "parakeet-1.1b"
    case cohereNanoQ4 = "cohere-nano-q4"

    var id: String { rawValue }

    var title: String {
        switch self {
        case .parakeet11B: return "Parakeet 1.1B"
        case .cohereNanoQ4: return "Cohere Nano Q4"
        }
    }

    var caption: String {
        switch self {
        case .parakeet11B: return "Recommended for limited RAM or lower resource use."
        case .cohereNanoQ4: return "Fewer errors on our meeting replay. Uses more memory."
        }
    }
}

enum ScarecrowTranscriptionRecoveryAction: String, Equatable, Sendable {
    case updateWorker = "update_worker"
    case installModel = "install_model"
}

/// What the speech daemon reports about the Cohere Nano Q4 files. Scarecrow
/// never installs them: only `.ready` makes the model selectable.
enum ScarecrowCohereAvailability: Equatable, Sendable {
    case ready
    case notInstalled
    case partial
    case invalid
    case updateRequired
}

struct ScarecrowTranscriptionModelState: Equatable, Sendable {
    enum Status: Equatable, Sendable {
        case ok
        case saved
        case unchanged
        case stale
        case refused(code: String?, recovery: ScarecrowTranscriptionRecoveryAction?)
    }

    let status: Status
    let revision: Int
    let selected: ScarecrowTranscriptionModelChoice
    /// Model of the recording in progress; `nil` when nothing is recording.
    let active: ScarecrowTranscriptionModelChoice?
    let cohere: ScarecrowCohereAvailability
    /// Terminal command that installs the files; `nil` when none is needed.
    let installCommand: String?
    /// Typed load failure (for example `cohere_assets_invalid`) still outstanding.
    let failureCode: String?
}

@MainActor
protocol ScarecrowTranscriptionModelServing: AnyObject {
    typealias Completion = @MainActor (Result<ScarecrowTranscriptionModelState, Error>) -> Void
    func load(completion: @escaping Completion)
    /// Reads again and forgets an outstanding load failure (the owner reinstalled).
    func recheck(completion: @escaping Completion)
    func select(_ choice: ScarecrowTranscriptionModelChoice, expectedRevision: Int, completion: @escaping Completion)
}

/// Transcription model selection transport over `component_settings`.
@MainActor
final class ScarecrowBridgeTranscriptionModelClient: ScarecrowTranscriptionModelServing {
    static let capability = "transcription_model_v1"
    private let transport: (any ScarecrowComponentCommandServing)?
    private let deadline: TimeInterval
    private var activeCommand: UUID?

    init(bridge: any ScarecrowBridgeServing, deadline: TimeInterval = 12) {
        self.transport = bridge as? any ScarecrowComponentCommandServing
        self.deadline = deadline
        precondition(deadline.isFinite && deadline > 0 && deadline <= 30)
    }

    func load(completion: @escaping Completion) {
        send(["transcription_action": "read"], completion: completion)
    }

    func recheck(completion: @escaping Completion) {
        send(["transcription_action": "recheck"], completion: completion)
    }

    func select(_ choice: ScarecrowTranscriptionModelChoice, expectedRevision: Int, completion: @escaping Completion) {
        guard expectedRevision >= 0, expectedRevision < 9_007_199_254_740_992 else {
            completion(.failure(ScarecrowBridgeClientError.invalidFrame))
            return
        }
        send([
            "transcription_action": "select",
            "transcription_model": choice.rawValue,
            "expected_transcription_revision": expectedRevision,
        ], completion: completion)
    }

    private func send(_ payload: [String: Any], completion: @escaping Completion) {
        guard let transport else {
            completion(.failure(ScarecrowBridgeClientError.commandFailed(
                "Transcription model settings are unavailable.")))
            return
        }
        guard activeCommand == nil else {
            completion(.failure(ScarecrowBridgeClientError.commandFailed(
                "A transcription model request is already in progress.", code: "component_busy")))
            return
        }
        let ticket = UUID()
        activeCommand = ticket
        let requestID = UUID().uuidString
        var request = payload
        request["deadline"] = deadline
        let timeout = deadline
        let action = payload["transcription_action"] as? String
        Task { @MainActor [weak self] in
            let result: Result<ScarecrowTranscriptionModelState, Error>
            do {
                let (response, generation) = try await ScarecrowComponentCommandGate.send(
                    through: transport,
                    name: "component_settings",
                    payload: request,
                    requestID: requestID,
                    timeout: timeout,
                    while: { [weak self] in self?.activeCommand == ticket }
                )
                let body = response.payloadDictionary
                guard response.requestID == requestID,
                      response.command == "component_settings",
                      body["request_id"] as? String == requestID,
                      recordingWireInteger(body["generation"]) == generation else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                guard response.ok else {
                    throw ScarecrowBridgeClientError.commandFailed(
                        "Transcription settings request \(response.errorCode ?? "failed"). Reload before retrying.",
                        code: response.errorCode)
                }
                result = .success(try Self.decode(body))
            } catch let ScarecrowBridgeClientError.commandFailed(_, code) where code == "update_worker" {
                // An older runtime cannot report on Cohere: show that, never an error.
                let status: ScarecrowTranscriptionModelState.Status = action == "select"
                    ? .refused(code: "update_worker", recovery: .updateWorker)
                    : .ok
                result = .success(.init(
                    status: status,
                    revision: 0,
                    selected: .parakeet11B,
                    active: nil,
                    cohere: .updateRequired,
                    installCommand: nil,
                    failureCode: nil))
            } catch {
                result = .failure(error)
            }
            guard let self, self.activeCommand == ticket else { return }
            self.activeCommand = nil
            completion(result)
        }
    }

    /// An optional text field may be omitted or null; a present value of any
    /// other type is a malformed frame, never silently "absent".
    private static func optionalString(
        _ dict: [String: Any], _ key: String, limit: Int
    ) throws -> String? {
        guard let raw = dict[key], !(raw is NSNull) else { return nil }
        guard let text = raw as? String else { throw ScarecrowBridgeClientError.invalidFrame }
        return text.isEmpty ? nil : String(text.prefix(limit))
    }

    static func decode(_ body: [String: Any]) throws -> ScarecrowTranscriptionModelState {
        guard let value = body["transcription_model"] as? [String: Any],
              let statusName = value["status"] as? String,
              let revision = recordingWireInteger(value["revision"]), revision >= 0,
              let selectedRaw = value["selected"] as? String,
              let cohereDict = value["cohere"] as? [String: Any],
              let availabilityRaw = cohereDict["availability"] as? String else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        // A runtime that advertised transcription_model_v1 sends exactly the
        // catalogue keys. An unknown one must never display as Parakeet.
        guard let selected = ScarecrowTranscriptionModelChoice(rawValue: selectedRaw) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        var active: ScarecrowTranscriptionModelChoice?
        if let rawActive = value["active"], !(rawActive is NSNull) {
            guard let dict = rawActive as? [String: Any],
                  let key = dict["key"] as? String,
                  let choice = ScarecrowTranscriptionModelChoice(rawValue: key) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            active = choice
        }
        let code = try optionalString(value, "code", limit: 64)
        var recovery: ScarecrowTranscriptionRecoveryAction?
        if let rawRecovery = value["recovery_action"], !(rawRecovery is NSNull) {
            guard let name = rawRecovery as? String,
                  let action = ScarecrowTranscriptionRecoveryAction(rawValue: name) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            recovery = action
        }

        let status: ScarecrowTranscriptionModelState.Status
        switch statusName {
        case "ok": status = .ok
        case "saved": status = .saved
        case "unchanged": status = .unchanged
        case "stale": status = .stale
        case "refused": status = .refused(code: code, recovery: recovery)
        default: throw ScarecrowBridgeClientError.invalidFrame
        }

        let cohere: ScarecrowCohereAvailability
        switch availabilityRaw {
        case "ready": cohere = .ready
        case "not_installed": cohere = .notInstalled
        case "partial": cohere = .partial
        case "invalid": cohere = .invalid
        case "update_required": cohere = .updateRequired
        default: throw ScarecrowBridgeClientError.invalidFrame
        }
        let installCommand = try optionalString(cohereDict, "install_command", limit: 256)
        let failureCode = try optionalString(cohereDict, "failure_code", limit: 64)
        return .init(
            status: status, revision: revision, selected: selected, active: active,
            cohere: cohere, installCommand: installCommand, failureCode: failureCode)
    }
}
