import CryptoKit
import Foundation
import SwiftUI
import ScarecrowShared

@MainActor
final class ScarecrowSummaryRegenerationCoordinator: ObservableObject {
    enum State: String, Equatable, Sendable {
        case queued, running, cancelling, checking, refreshing
        case unknown, completed, failed, cancelled, preserved
    }

    struct Operation: Equatable, Sendable {
        let key: String
        let address: String
        let revision: Int
        let inputDigest: String
        let attemptID: UUID
        let requestIntentID: String
        let trigger: String
        var intentID: String
        var intentDigest: String?
        var ownerState: String?
        var state: State
        var message: String
        var responseEpoch: UInt64 = 0
        var completionHandled = false
    }

    typealias Submit = (String, Int, String, String, String) async throws -> ScarecrowSummaryRegenerationJobStatus
    typealias JobAction = (String, String) async throws -> ScarecrowSummaryRegenerationJobStatus
    typealias Cancel = (String, String) async throws -> ScarecrowSummaryRegenerationJobStatus
    typealias Completion = @MainActor () async -> Void

    @Published private(set) var operations: [String: Operation] = [:]
    private var statusChecks: Set<UUID> = []
    private var completionHandlers: [UUID: Completion] = [:]
    private var submitOperation: Submit?
    private var startOperation: JobAction?
    private var statusOperation: JobAction?
    private var cancelOperation: Cancel?
    private var namespace = "synthetic"

    func configure(client: ScarecrowRecordingDocumentClient, namespace: String) {
        self.namespace = namespace
        submitOperation = { address, revision, digest, intent, trigger in
            try await client.regenerateSummary(sessionID: address, expectedRevision: revision,
                expectedInputDigest: digest, intentID: intent, trigger: trigger)
        }
        startOperation = { intent, digest in
            try await client.startSummaryRegeneration(intentID: intent, expectedIntentDigest: digest)
        }
        statusOperation = { intent, digest in
            try await client.summaryRegenerationStatus(intentID: intent, expectedIntentDigest: digest)
        }
        cancelOperation = { intent, digest in
            try await client.cancelSummaryRegeneration(intentID: intent, expectedIntentDigest: digest)
        }
    }

    func configureOperations(
        submit: @escaping Submit,
        start: @escaping JobAction,
        status: @escaping JobAction,
        cancel: @escaping Cancel
    ) {
        submitOperation = submit
        startOperation = start
        statusOperation = status
        cancelOperation = cancel
    }

    func operation(namespace: String, address: String, revision: Int, inputDigest: String) -> Operation? {
        operations[Self.operationKey(namespace: namespace, address: address,
            revision: revision, inputDigest: inputDigest)]
    }

    static func operationKey(namespace: String, address: String, revision: Int, inputDigest: String) -> String {
        sha256("\(namespace)\u{0}\(address)\u{0}\(revision)\u{0}\(inputDigest)")
    }

    func verifiedTranscriptSeal(address: String, revision: Int, inputDigest: String,
                                onCompletion: @escaping Completion) {
        guard revision >= 0, ScarecrowHex.isLowercaseSHA256(inputDigest) else { return }
        let key = Self.operationKey(namespace: namespace, address: address,
            revision: revision, inputDigest: inputDigest)
        guard operations[key] == nil else { return }
        launch(key: key, address: address, revision: revision,
            inputDigest: inputDigest, trigger: "sealed_transcript", onCompletion: onCompletion)
    }

    func regenerateExplicitly(namespace: String, address: String, revision: Int, inputDigest: String,
                              onCompletion: @escaping Completion) {
        guard revision >= 0, ScarecrowHex.isLowercaseSHA256(inputDigest) else { return }
        let key = Self.operationKey(namespace: namespace, address: address,
            revision: revision, inputDigest: inputDigest)
        if let current = operations[key], Self.blocksNewAttempt(current.state) { return }
        launch(key: key, address: address, revision: revision,
            inputDigest: inputDigest, trigger: "explicit", onCompletion: onCompletion)
    }

    func cancel(namespace: String, address: String, revision: Int, inputDigest: String) {
        let key = Self.operationKey(namespace: namespace, address: address,
            revision: revision, inputDigest: inputDigest)
        guard let operation = operations[key],
              operation.state == .queued || operation.state == .running,
              let digest = operation.intentDigest,
              let cancelOperation else { return }
        guard let responseEpoch = setLocalState(key: key, attemptID: operation.attemptID,
            state: .cancelling, message: "Cancelling summary regeneration…") else { return }
        Task { @MainActor [weak self] in
            guard let self else { return }
            do {
                let response = try await cancelOperation(operation.intentID, digest)
                let applied = try await self.applyTerminalOrStatus(
                    response, key: key, attemptID: operation.attemptID,
                    expectedIntentID: operation.intentID, expectedDigest: digest,
                    responseEpoch: responseEpoch)
                guard applied else { return }
                guard Self.isTerminal(response.state) else {
                    self.markUnknown(key: key, attemptID: operation.attemptID,
                        expectedEpoch: responseEpoch,
                        message: "Cancellation could not be confirmed. Check status.")
                    return
                }
            } catch {
                self.markUnknown(key: key, attemptID: operation.attemptID,
                    expectedEpoch: responseEpoch,
                    message: "Cancellation could not be confirmed. Check status.")
            }
        }
    }

    /// Checks only the known owner. A request with no owner reply is retried
    /// with its original intent ID so admission can be recovered idempotently.
    func checkStatus(namespace: String, address: String, revision: Int, inputDigest: String) {
        let key = Self.operationKey(namespace: namespace, address: address,
            revision: revision, inputDigest: inputDigest)
        guard let operation = operations[key], operation.state == .unknown,
              !statusChecks.contains(operation.attemptID) else { return }
        statusChecks.insert(operation.attemptID)
        guard let responseEpoch = setLocalState(key: key, attemptID: operation.attemptID,
            state: .checking,
            message: operation.intentDigest == nil
                ? "Retrying the summary request…" : "Checking summary status…") else {
            statusChecks.remove(operation.attemptID)
            return
        }
        Task { @MainActor [weak self] in
            guard let self else { return }
            defer { self.statusChecks.remove(operation.attemptID) }
            do {
                if let digest = operation.intentDigest {
                    guard let statusOperation = self.statusOperation else {
                        throw ScarecrowBridgeClientError.invalidFrame
                    }
                    let response = try await statusOperation(operation.intentID, digest)
                    _ = try await self.reconcileOwnerReply(
                        response, key: key, operation: operation,
                        expectedIntentID: operation.intentID, expectedDigest: digest,
                        responseEpoch: responseEpoch, allowStart: false)
                } else {
                    guard let submitOperation = self.submitOperation else {
                        throw ScarecrowBridgeClientError.invalidFrame
                    }
                    let response = try await submitOperation(
                        operation.address, operation.revision, operation.inputDigest,
                        operation.requestIntentID, operation.trigger)
                    _ = try await self.reconcileOwnerReply(
                        response, key: key, operation: operation,
                        expectedIntentID: nil, expectedDigest: nil,
                        responseEpoch: responseEpoch, allowStart: false)
                }
            } catch {
                self.markUnknown(key: key, attemptID: operation.attemptID,
                    expectedEpoch: responseEpoch,
                    message: operation.intentDigest == nil
                        ? "We still couldn’t confirm the request. Retry request."
                        : "The summary status is still unknown. Check status.")
            }
        }
    }

    /// Resumes the already-admitted owner intent. It never submits another job.
    func resume(namespace: String, address: String, revision: Int, inputDigest: String) {
        let key = Self.operationKey(namespace: namespace, address: address,
            revision: revision, inputDigest: inputDigest)
        guard let operation = operations[key], operation.state == .unknown,
              operation.ownerState == "admitted" || operation.ownerState == "deferred",
              let digest = operation.intentDigest, let startOperation else { return }
        guard let responseEpoch = setLocalState(key: key, attemptID: operation.attemptID,
            state: .queued, message: "Resuming the queued summary…") else { return }
        Task { @MainActor [weak self] in
            guard let self else { return }
            do {
                let response = try await startOperation(operation.intentID, digest)
                _ = try await self.reconcileOwnerReply(
                    response, key: key, operation: operation,
                    expectedIntentID: operation.intentID, expectedDigest: digest,
                    responseEpoch: responseEpoch, allowStart: false)
            } catch {
                await self.recoverStartedOwner(
                    key: key, operation: operation, digest: digest,
                    responseEpoch: responseEpoch)
            }
        }
    }

    private func launch(key: String, address: String, revision: Int,
                        inputDigest: String, trigger: String,
                        onCompletion: @escaping Completion) {
        guard let submitOperation, let startOperation, let statusOperation else {
            let attemptID = UUID()
            let requestID = "summary-regen-\(attemptID.uuidString.lowercased())"
            operations[key] = .init(key: key, address: address, revision: revision,
                inputDigest: inputDigest, attemptID: attemptID, requestIntentID: requestID,
                trigger: trigger, intentID: requestID, intentDigest: nil, ownerState: nil,
                state: .failed, message: "Summary regeneration is unavailable.")
            return
        }
        let attemptID = UUID()
        let requestIntentID = "summary-regen-\(attemptID.uuidString.lowercased())"
        operations[key] = .init(key: key, address: address, revision: revision,
            inputDigest: inputDigest, attemptID: attemptID, requestIntentID: requestIntentID,
            trigger: trigger, intentID: requestIntentID, intentDigest: nil, ownerState: nil,
            state: .queued, message: "Queued for summary generation…")
        completionHandlers[attemptID] = onCompletion
        Task { @MainActor [weak self] in
            guard let self else { return }
            await self.runInitial(
                key: key, attemptID: attemptID, requestIntentID: requestIntentID,
                submit: submitOperation, start: startOperation, status: statusOperation)
        }
    }

    private func runInitial(key: String, attemptID: UUID, requestIntentID: String,
                            submit: Submit, start: @escaping JobAction,
                            status: @escaping JobAction) async {
        guard let initial = currentOperation(key: key, attemptID: attemptID) else { return }
        do {
            let response = try await submit(
                initial.address, initial.revision, initial.inputDigest,
                requestIntentID, initial.trigger)
            _ = try await reconcileOwnerReply(
                response, key: key, operation: initial,
                expectedIntentID: nil, expectedDigest: nil,
                responseEpoch: initial.responseEpoch, allowStart: true,
                start: start, status: status)
        } catch {
            guard let operation = currentOperation(key: key, attemptID: attemptID),
                  !Self.isTerminal(operation.state),
                  operation.state != .cancelling else { return }
            if let digest = operation.intentDigest {
                await settleAfterUncertainOwnerCall(key: key, operation: operation, digest: digest)
            } else {
                markUnknown(key: key, attemptID: attemptID,
                    expectedEpoch: initial.responseEpoch,
                    message: "We couldn’t confirm whether the summary request was accepted. Retry request.")
            }
        }
    }

    private func pollOwner(_ first: ScarecrowSummaryRegenerationJobStatus,
                           key: String, attemptID: UUID,
                           start: JobAction? = nil, status: JobAction? = nil,
                           allowStart: Bool, responseEpoch: UInt64? = nil) async {
        guard let start = start ?? startOperation,
              let status = status ?? statusOperation,
              let initial = currentOperation(key: key, attemptID: attemptID),
              let digest = initial.intentDigest else { return }
        var job = first
        var mayStart = allowStart
        let pollEpoch = responseEpoch ?? initial.responseEpoch
        let deadline = ContinuousClock.now + .seconds(150)
        while true {
            guard let operation = currentOperation(key: key, attemptID: attemptID),
                  operation.responseEpoch == pollEpoch,
                  operation.state == .queued || operation.state == .running else { return }
            if Self.isTerminal(job.state) { return }
            guard ContinuousClock.now < deadline else {
                await settleAfterUncertainOwnerCall(key: key, operation: operation, digest: digest)
                return
            }
            do {
                try await Task.sleep(for: .milliseconds(250))
                guard let current = currentOperation(key: key, attemptID: attemptID),
                      current.responseEpoch == pollEpoch,
                      current.state == .queued || current.state == .running else { return }
                if job.state == "deferred" || job.state == "admitted" {
                    guard mayStart else {
                        markUnknown(key: key, attemptID: attemptID,
                            ownerState: job.state,
                            expectedEpoch: pollEpoch,
                            message: "The summary is queued and ready to resume.")
                        return
                    }
                    mayStart = false
                    job = try await start(current.intentID, digest)
                } else {
                    job = try await status(current.intentID, digest)
                }
                guard let latest = currentOperation(key: key, attemptID: attemptID),
                      latest.responseEpoch == pollEpoch else { return }
                let applied = try await applyTerminalOrStatus(
                    job, key: key, attemptID: attemptID,
                    expectedIntentID: current.intentID, expectedDigest: digest,
                    responseEpoch: pollEpoch)
                guard applied else { return }
                if job.state == "admitted" || job.state == "deferred" {
                    markUnknown(key: key, attemptID: attemptID,
                        ownerState: job.state, expectedEpoch: pollEpoch,
                        message: "The summary is queued and ready to resume.")
                    return
                }
            } catch {
                guard let current = currentOperation(key: key, attemptID: attemptID),
                      current.responseEpoch == pollEpoch,
                      current.state == .queued || current.state == .running else { return }
                await settleAfterUncertainOwnerCall(key: key, operation: current, digest: digest)
                return
            }
        }
    }

    /// A failed poll is ambiguous. Ask the owner to cancel and trust only a
    /// correctly correlated terminal response. A failed cancellation remains
    /// recoverable through the read-only status action.
    private func settleAfterUncertainOwnerCall(key: String, operation: Operation,
                                               digest: String) async {
        guard let cancelOperation else {
            markUnknown(key: key, attemptID: operation.attemptID,
                expectedEpoch: operation.responseEpoch,
                message: "The summary status is unknown. Check status.")
            return
        }
        guard let responseEpoch = setLocalState(key: key, attemptID: operation.attemptID,
            state: .cancelling, message: "Checking summary status…") else { return }
        do {
            let response = try await cancelOperation(operation.intentID, digest)
            let applied = try await applyTerminalOrStatus(
                response, key: key, attemptID: operation.attemptID,
                expectedIntentID: operation.intentID, expectedDigest: digest,
                responseEpoch: responseEpoch)
            guard applied else { return }
            if !Self.isTerminal(response.state) {
                markUnknown(key: key, attemptID: operation.attemptID,
                    expectedEpoch: responseEpoch,
                    message: "The summary is still queued or running. Check status.")
            }
        } catch {
            markUnknown(key: key, attemptID: operation.attemptID,
                expectedEpoch: responseEpoch,
                message: "The summary status is unknown. Check status.")
        }
    }

    private func recoverStartedOwner(key: String, operation: Operation, digest: String,
                                     responseEpoch: UInt64) async {
        guard currentOperation(key: key, attemptID: operation.attemptID)?.responseEpoch
                == responseEpoch else { return }
        guard let statusOperation else {
            markUnknown(key: key, attemptID: operation.attemptID,
                expectedEpoch: responseEpoch,
                message: "The summary status is unknown. Check status.")
            return
        }
        do {
            let response = try await statusOperation(operation.intentID, digest)
            _ = try await reconcileOwnerReply(
                response, key: key, operation: operation,
                expectedIntentID: operation.intentID, expectedDigest: digest,
                responseEpoch: responseEpoch, allowStart: false)
        } catch {
            markUnknown(key: key, attemptID: operation.attemptID,
                expectedEpoch: responseEpoch,
                message: "The queued summary could not be resumed. Check status.")
        }
    }

    private func reconcileOwnerReply(_ response: ScarecrowSummaryRegenerationJobStatus,
                                     key: String, operation: Operation,
                                     expectedIntentID: String?, expectedDigest: String?,
                                     responseEpoch: UInt64, allowStart: Bool,
                                     start: JobAction? = nil,
                                     status: JobAction? = nil) async throws -> Bool {
        let ownerID = expectedIntentID ?? response.intentID
        let ownerDigest = expectedDigest ?? response.intentDigest
        let applied = try await applyTerminalOrStatus(
            response, key: key, attemptID: operation.attemptID,
            expectedIntentID: ownerID, expectedDigest: ownerDigest,
            responseEpoch: responseEpoch)
        guard applied, !Self.isTerminal(response.state) else { return applied }
        if response.state == "running" {
            Task { @MainActor [weak self] in
                guard let self else { return }
                await self.pollOwner(
                    response, key: key, attemptID: operation.attemptID,
                    start: start, status: status,
                    allowStart: false, responseEpoch: responseEpoch)
            }
        } else if allowStart {
            Task { @MainActor [weak self] in
                guard let self else { return }
                await self.pollOwner(
                    response, key: key, attemptID: operation.attemptID,
                    start: start, status: status,
                    allowStart: true, responseEpoch: responseEpoch)
            }
        } else {
            markUnknown(key: key, attemptID: operation.attemptID,
                ownerState: response.state,
                expectedEpoch: responseEpoch,
                message: "The summary is queued and ready to resume.")
        }
        return true
    }

    private func applyTerminalOrStatus(_ status: ScarecrowSummaryRegenerationJobStatus,
                                       key: String, attemptID: UUID,
                                       expectedIntentID: String, expectedDigest: String,
                                       responseEpoch: UInt64) async throws -> Bool {
        try Self.validate(status, intentID: expectedIntentID,
            intentDigest: expectedDigest)
        guard var operation = currentOperation(key: key, attemptID: attemptID),
              operation.responseEpoch == responseEpoch,
              !Self.isTerminal(operation.state) else { return false }
        if operation.state == .cancelling && !Self.isTerminal(status.state) {
            return true
        }
        operation.intentID = status.intentID
        operation.intentDigest = status.intentDigest
        operation.ownerState = status.state
        if status.state == "completed" {
            guard !operation.completionHandled else { return true }
            operation.completionHandled = true
            operation.state = .refreshing
            operation.message = "Summary completed. Updating the recording…"
            operations[key] = operation
            let completion = completionHandlers.removeValue(forKey: attemptID)
            await completion?()
            guard var current = currentOperation(key: key, attemptID: attemptID),
                  current.state == .refreshing else { return true }
            current.state = .completed
            current.message = Self.message(for: "completed")
            operations[key] = current
            return true
        }
        operation.state = Self.visibleState(for: status.state)
        operation.message = Self.message(for: status.state)
        operations[key] = operation
        if Self.isTerminal(status.state) {
            completionHandlers.removeValue(forKey: attemptID)
        }
        return true
    }

    private func currentOperation(key: String, attemptID: UUID) -> Operation? {
        guard let operation = operations[key], operation.attemptID == attemptID else { return nil }
        return operation
    }

    @discardableResult
    private func setLocalState(key: String, attemptID: UUID, state: State,
                               message: String) -> UInt64? {
        guard var operation = currentOperation(key: key, attemptID: attemptID),
              !Self.isTerminal(operation.state) else { return nil }
        operation.responseEpoch &+= 1
        operation.state = state
        operation.message = message
        operations[key] = operation
        return operation.responseEpoch
    }

    private func markUnknown(key: String, attemptID: UUID,
                             ownerState: String? = nil, expectedEpoch: UInt64? = nil,
                             message: String) {
        guard var operation = currentOperation(key: key, attemptID: attemptID),
              !Self.isTerminal(operation.state) else { return }
        if let expectedEpoch, operation.responseEpoch != expectedEpoch { return }
        operation.state = .unknown
        operation.responseEpoch &+= 1
        operation.ownerState = ownerState
        operation.message = message
        operations[key] = operation
    }

    private static func blocksNewAttempt(_ state: State) -> Bool {
        switch state {
        case .queued, .running, .cancelling, .checking, .refreshing, .unknown:
            return true
        case .completed, .failed, .cancelled, .preserved:
            return false
        }
    }

    private static func isTerminal(_ state: String) -> Bool {
        ["completed", "failed", "cancelled", "preserved"].contains(state)
    }

    private static func isTerminal(_ state: State) -> Bool {
        switch state {
        case .completed, .failed, .cancelled, .preserved, .refreshing: return true
        case .queued, .running, .cancelling, .checking, .unknown: return false
        }
    }

    private static func visibleState(for ownerState: String) -> State {
        switch ownerState {
        case "completed": return .completed
        case "failed": return .failed
        case "cancelled": return .cancelled
        case "preserved": return .preserved
        case "running": return .running
        default: return .queued
        }
    }

    private static func validate(_ status: ScarecrowSummaryRegenerationJobStatus,
                                 intentID: String? = nil,
                                 intentDigest: String? = nil) throws {
        guard status.kind == "summary_regeneration", isSafeSummaryVersionID(status.intentID),
              ScarecrowHex.isLowercaseSHA256(status.intentDigest),
              ["admitted", "deferred", "running", "completed", "failed", "cancelled", "preserved"].contains(status.state) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        if let intentID, status.intentID != intentID {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        if let intentDigest, status.intentDigest != intentDigest {
            throw ScarecrowBridgeClientError.invalidFrame
        }
    }

    private static func message(for state: String) -> String {
        switch state {
        case "running": return "Generating summary…"
        case "completed": return "Summary regenerated."
        case "failed": return "Regeneration failed. Retry when ready."
        case "cancelled": return "Regeneration cancelled."
        case "preserved": return "Your selected summary was preserved."
        case "deferred", "admitted": return "Queued for summary generation…"
        default: return "Queued for summary generation…"
        }
    }

    private static func sha256(_ value: String) -> String {
        SHA256.hash(data: Data(value.utf8)).map { String(format: "%02x", $0) }.joined()
    }
}


extension ScarecrowRecordingDetailViewModel {
    /// Describe the selected body, using origin metadata only from its verified snapshot.
    var selectedSummaryProvenance: String? {
        guard let document else { return nil }
        guard let selectedID = document.selectedSummaryVersionID else {
            return (document.summaryText ?? "").isEmpty ? nil
                : "Legacy original-source snapshot · unknown provenance"
        }
        var title = "Selected verified summary"
        if let list = summaryVersionList, list.recordingID == document.sessionID,
           list.revision == document.revision, list.inputDigest == document.inputDigest,
           list.selectedVersionID == selectedID,
           let selected = list.versions.first(where: { $0.versionID == selectedID && $0.selected }) {
            switch selected.origin {
            case "model", "targeted": title = "Selected generated summary"
            case "human": title = "Selected human summary"
            case "export": title = "Selected exported summary"
            default: break
            }
        }
        let freshness = document.selectedSummaryStale
            ? "out of date after transcript changes" : "current input"
        return "\(title) · \(freshness)"
    }

    func handleVerifiedTranscriptSeal(_ request: InlineRequest, draft: InlineDraft,
                                      receipt: ScarecrowRecordingMutationReceipt?,
                                      document: ScarecrowRecordingDocument) {
        guard request.operation == "seal", draft.kind == "transcript",
              let receipt, receipt.action == "human_transcript" else { return }
        scheduleVerifiedTranscriptSeal(address: draft.address, document: document)
    }

    func scheduleVerifiedTranscriptSeal(address: String, document: ScarecrowRecordingDocument) {
        guard let inputDigest = document.inputDigest else { return }
        let currentNamespace = namespace
        summaryRegeneration.verifiedTranscriptSeal(address: address, revision: document.revision,
            inputDigest: inputDigest) { [weak self] in
                await self?.reloadAfterSummaryRegeneration(address: address, inputDigest: inputDigest,
                    namespace: currentNamespace)
            }
    }

    func regenerateSummaryExplicitly() {
        guard let row, let document, let inputDigest = document.inputDigest else { return }
        let address = row.canonicalDirectoryName, currentNamespace = namespace
        summaryRegeneration.regenerateExplicitly(namespace: currentNamespace, address: address,
            revision: document.revision, inputDigest: inputDigest) { [weak self] in
                await self?.reloadAfterSummaryRegeneration(address: address, inputDigest: inputDigest,
                    namespace: currentNamespace)
            }
    }

    func cancelSummaryRegeneration() {
        guard let row, let document, let inputDigest = document.inputDigest else { return }
        summaryRegeneration.cancel(namespace: namespace, address: row.canonicalDirectoryName,
            revision: document.revision, inputDigest: inputDigest)
    }

    private func reloadAfterSummaryRegeneration(address: String, inputDigest: String, namespace: String) async {
        guard self.namespace == namespace, row?.canonicalDirectoryName == address,
              document?.inputDigest == inputDigest else { return }
        do {
            let loaded = try await load(address)
            guard self.namespace == namespace, row?.canonicalDirectoryName == address,
                  document?.inputDigest == inputDigest, loaded.inputDigest == inputDigest else { return }
            document = loaded
            await reloadSummaryVersions()
        } catch {
            guard self.namespace == namespace, row?.canonicalDirectoryName == address,
                  document?.inputDigest == inputDigest else { return }
            errorMessage = "Summary regenerated. Reload the recording to verify it."
        }
    }
}
