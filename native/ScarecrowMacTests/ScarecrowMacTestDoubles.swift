import CryptoKit
import Foundation
import SwiftUI
import XCTest
@testable @_spi(Testing) import ScarecrowMac
@_spi(Testing) import ScarecrowShared

@MainActor
final class FakeBridge: ScarecrowBridgeServing {
    struct SentCommand { let name: String; let payload: [String: String] }
    struct SentDecision { let request: ScarecrowBridgeDecisionRequest; let value: String; let accepted: Bool; let note: String? }
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var commands: [SentCommand] = []
    /// Everything except the read-only annotation snapshot request, which the
    /// model now issues on its own whenever it attaches to a live session.
    /// Tests that count or index the owner's ACTIONS want this one.
    var actionCommands: [SentCommand] { commands.filter { $0.name != "annotations" } }
    var decisions: [SentDecision] = []
    var connectionCalls: [String] = []
    var reconfiguredDirectories: [String] = []
    var commandError: Error?
    var commandErrors: [String: Error] = [:]
    var reportTemplateRows: [[String: Any]] = [
        ["id": "meeting-report", "label": "Meeting Report"],
        ["id": "one-on-one", "label": "One-on-one"],
    ]
    var beforeCommandReturns: ((String) -> Void)?
    var delaysCommands = false
    /// Serves `sendDocumentCommand` when set; otherwise only the report-template read is answered.
    var documentOperation: ((String, [String: Any], String) throws -> ScarecrowRecordingDocumentResponse)?
    /// Never answers `recall_organization`, to exercise the caller's timeout.
    var holdRecallOrganization = false
    var delaysDecisions = false
    var rejectsOverlappingCommands = false
    var holdReadCommands = false
    var busyInputResponsesRemaining = 0
    private var inFlightCommand: String?
    private var commandContinuation: CheckedContinuation<Void, Never>?
    private var decisionContinuation: CheckedContinuation<Void, Never>?

    func connect() async { connectionCalls.append("connect") }
    func disconnect() { connectionCalls.append("disconnect") }
    func reconfigure(recordingsDirectory: URL) async {
        reconfiguredDirectories.append(recordingsDirectory.standardizedFileURL.path)
    }
    func send(command: String, payload: [String: String]) async throws {
        commands.append(.init(name: command, payload: payload))
        var ownsAdmission = false
        defer {
            if ownsAdmission { inFlightCommand = nil }
        }
        if rejectsOverlappingCommands {
            if let inFlightCommand {
                emit(.init(
                    name: "warning", state: .recording, text: "command operation is active",
                    source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
                throw ScarecrowBridgeClientError.commandFailed("command operation is active")
            }
            inFlightCommand = command
            ownsAdmission = true
        }
        if delaysCommands {
            await withCheckedContinuation { continuation in
                commandContinuation = continuation
            }
        }
        if holdReadCommands && (command == "annotations" || command == "input_devices") {
            try await Task.sleep(for: .milliseconds(30))
        }
        if command == "input_devices", busyInputResponsesRemaining > 0 {
            busyInputResponsesRemaining -= 1
            emit(.init(
                name: "warning", state: .idle, text: "command operation is active",
                source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
            throw ScarecrowBridgeClientError.commandFailed("command operation is active")
        }
        beforeCommandReturns?(command)
        if let error = commandErrors[command] { throw error }
        if let commandError { throw commandError }
    }

    func sendDocumentCommand(
        name: String, payload: [String: Any], requestID: String
    ) async throws -> ScarecrowRecordingDocumentResponse {
        if holdRecallOrganization, payload["op"] as? String == "recall_organization" {
            try await Task.sleep(for: .seconds(60))
        }
        if let documentOperation { return try documentOperation(name, payload, requestID) }
        guard name == "recording_report_templates" else {
            throw ScarecrowBridgeClientError.unsupportedDocuments
        }
        return .init(requestID: requestID, command: name, ok: true, state: "stopped", payload: [
            "schema_version": 1,
            "templates": reportTemplateRows,
        ])
    }

    func resumeCommand() {
        let continuation = commandContinuation
        commandContinuation = nil
        continuation?.resume()
    }
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {
        decisions.append(.init(request: request, value: value, accepted: accepted, note: note))
        if delaysDecisions {
            await withCheckedContinuation { continuation in
                decisionContinuation = continuation
            }
        }
    }
    func resumeDecision() {
        let continuation = decisionContinuation
        decisionContinuation = nil
        continuation?.resume()
    }
    func emit(_ event: ScarecrowBridgeEvent) { onEvent?(event) }
    func emitConnection(_ state: ScarecrowBridgeConnectionState) { onConnectionState?(state) }
}

@MainActor
final class FakeMicrophonePermission: ScarecrowMacMicrophonePermissionProviding {
    private(set) var recordingPermission: ScarecrowMacMicrophonePermissionState
    let requestedState: ScarecrowMacMicrophonePermissionState
    private(set) var requestCount = 0

    init(granted: Bool) {
        recordingPermission = granted ? .allowed : .denied
        requestedState = recordingPermission
    }

    init(
        state: ScarecrowMacMicrophonePermissionState,
        requestedState: ScarecrowMacMicrophonePermissionState
    ) {
        recordingPermission = state
        self.requestedState = requestedState
    }

    func requestRecordingPermission() async -> Bool {
        requestCount += 1
        recordingPermission = requestedState
        return requestedState == .allowed
    }
}

func temporaryDirectory(for testCase: XCTestCase) throws -> URL {
    let url = FileManager.default.temporaryDirectory
        .appendingPathComponent("scarecrow-mac-\(UUID().uuidString)", isDirectory: true)
    // Create a unique leaf atomically so teardown cannot claim a path another
    // process created after a UUID collision.
    try FileManager.default.createDirectory(at: url, withIntermediateDirectories: false)
    testCase.addTeardownBlock {
        try? FileManager.default.removeItem(at: url)
    }
    return url
}
