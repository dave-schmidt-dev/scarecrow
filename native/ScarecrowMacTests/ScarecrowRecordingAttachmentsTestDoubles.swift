@testable import ScarecrowMac
import XCTest

@MainActor
final class AttachmentEventLog {
    var entries: [String] = []
}

/// Records every `recording_attachments` request; never touches a runtime.
@MainActor
final class FakeAttachmentService: ScarecrowRecordingAttachmentsService {
    enum Call: Equatable {
        case list(String)
        case add(String, String)
        case remove(String, String)
    }

    let log: AttachmentEventLog
    var isSupported = true
    var calls: [Call] = []
    var listResult = ScarecrowRecordingAttachmentsList(revision: 0, items: [])
    var addResults: [Result<ScarecrowRecordingAttachmentAddResult, Error>] = []
    var removeResult: Result<ScarecrowRecordingAttachmentsList, Error> =
        .success(.init(revision: 0, items: []))
    var failList: Error?
    var holdNextList = false
    var holdNextAdd = false
    private var heldList: CheckedContinuation<ScarecrowRecordingAttachmentsList, Error>?
    private var heldAdd: CheckedContinuation<ScarecrowRecordingAttachmentAddResult, Error>?

    init(log: AttachmentEventLog = AttachmentEventLog()) {
        self.log = log
    }

    var hasHeldList: Bool { heldList != nil }
    var hasHeldAdd: Bool { heldAdd != nil }

    func list(address: String) async throws -> ScarecrowRecordingAttachmentsList {
        calls.append(.list(address))
        log.entries.append("list:\(address)")
        if holdNextList {
            holdNextList = false
            return try await withCheckedThrowingContinuation { heldList = $0 }
        }
        if let failList { throw failList }
        return listResult
    }

    func add(address: String, sourcePath: String) async throws -> ScarecrowRecordingAttachmentAddResult {
        calls.append(.add(address, sourcePath))
        log.entries.append("add:\(sourcePath)")
        if holdNextAdd {
            holdNextAdd = false
            return try await withCheckedThrowingContinuation { heldAdd = $0 }
        }
        guard !addResults.isEmpty else {
            throw ScarecrowBridgeClientError.commandFailed("unexpected add")
        }
        return try addResults.removeFirst().get()
    }

    func remove(address: String, attachmentID: String) async throws -> ScarecrowRecordingAttachmentsList {
        calls.append(.remove(address, attachmentID))
        log.entries.append("remove:\(attachmentID)")
        return try removeResult.get()
    }

    func completeHeldList(_ result: Result<ScarecrowRecordingAttachmentsList, Error>) {
        heldList?.resume(with: result)
        heldList = nil
    }

    func completeHeldAdd(_ result: Result<ScarecrowRecordingAttachmentAddResult, Error>) {
        heldAdd?.resume(with: result)
        heldAdd = nil
    }
}

/// Records open, reveal, verify, and trash actions; never opens an app or the real Trash.
@MainActor
final class FakeAttachmentFiles: ScarecrowRecordingAttachmentFileSystem {
    let log: AttachmentEventLog
    var verify: (URL, String, String) throws -> URL = { root, address, storedName in
        root.appendingPathComponent(address, isDirectory: true)
            .appendingPathComponent("attachments", isDirectory: true)
            .appendingPathComponent(storedName, isDirectory: false)
    }
    var openResult = true
    var trashError: Error?

    init(log: AttachmentEventLog = AttachmentEventLog()) {
        self.log = log
    }

    func verifiedURL(libraryRoot: URL, address: String, storedName: String) throws -> URL {
        log.entries.append("verify")
        return try verify(libraryRoot, address, storedName)
    }

    func open(_ url: URL) -> Bool {
        log.entries.append("open")
        return openResult
    }

    func revealInFinder(_ url: URL) {
        log.entries.append("reveal")
    }

    func trash(_ url: URL) throws {
        log.entries.append("trash")
        if let trashError { throw trashError }
    }
}

/// Records service calls and their timeout; never touches a runtime.
@MainActor
final class AttachmentFakeBridge: ScarecrowBridgeServing {
    struct Call {
        let name: String
        let payload: [String: Any]
        let requestID: String
        let timeout: TimeInterval?
    }

    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var calls: [Call] = []
    var response = ScarecrowRecordingDocumentResponse(
        requestID: "", command: "recording_attachments", ok: true, state: "stopped", payload: [:])

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {}

    func sendDocumentCommand(name: String, payload: [String: Any],
                             requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        try reply(name: name, payload: payload, requestID: requestID, timeout: nil)
    }

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String,
                             timeout: TimeInterval) async throws -> ScarecrowRecordingDocumentResponse {
        try reply(name: name, payload: payload, requestID: requestID, timeout: timeout)
    }

    private func reply(name: String, payload: [String: Any], requestID: String,
                       timeout: TimeInterval?) throws -> ScarecrowRecordingDocumentResponse {
        calls.append(.init(name: name, payload: payload, requestID: requestID, timeout: timeout))
        return ScarecrowRecordingDocumentResponse(
            requestID: requestID, command: response.command, ok: response.ok,
            state: response.state, payloadData: response.payloadData,
            errorCode: response.errorCode, error: response.error)
    }
}
