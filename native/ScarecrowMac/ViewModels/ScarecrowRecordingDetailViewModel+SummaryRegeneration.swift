import CryptoKit
import Foundation
import SwiftUI
import ScarecrowShared

@MainActor
final class ScarecrowSummaryRegenerationCoordinator: ObservableObject {
    enum State: String, Equatable, Sendable {
        case queued, running, completed, failed, cancelled, preserved
    }

    struct Operation: Equatable, Sendable {
        let key: String
        let address: String
        let revision: Int
        let inputDigest: String
        let attempt: Int
        var intentID: String
        var intentDigest: String?
        var state: State
        var message: String
    }

    typealias Submit = (String, Int, String, String, String) async throws -> ScarecrowSummaryRegenerationJobStatus
    typealias JobAction = (String, String) async throws -> ScarecrowSummaryRegenerationJobStatus
    typealias Cancel = (String, String?) async throws -> ScarecrowSummaryRegenerationJobStatus

    @Published private(set) var operations: [String: Operation] = [:]
    private var attempts: [String: Int] = [:]
    private var tasks: [String: Task<Void, Never>] = [:]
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
                                onCompletion: @escaping @MainActor () async -> Void) {
        guard revision >= 0, ScarecrowHex.isLowercaseSHA256(inputDigest) else { return }
        let key = Self.operationKey(namespace: namespace, address: address,
            revision: revision, inputDigest: inputDigest)
        guard operations[key] == nil, tasks[key] == nil else { return }
        launch(key: key, namespace: namespace, address: address, revision: revision,
            inputDigest: inputDigest, trigger: "sealed_transcript", onCompletion: onCompletion)
    }

    func regenerateExplicitly(namespace: String, address: String, revision: Int, inputDigest: String,
                              onCompletion: @escaping @MainActor () async -> Void) {
        guard revision >= 0, ScarecrowHex.isLowercaseSHA256(inputDigest) else { return }
        let key = Self.operationKey(namespace: namespace, address: address,
            revision: revision, inputDigest: inputDigest)
        guard tasks[key] == nil else { return }
        launch(key: key, namespace: namespace, address: address, revision: revision,
            inputDigest: inputDigest, trigger: "explicit", onCompletion: onCompletion)
    }

    func cancel(namespace: String, address: String, revision: Int, inputDigest: String) {
        let key = Self.operationKey(namespace: namespace, address: address,
            revision: revision, inputDigest: inputDigest)
        guard let operation = operations[key], operation.state == .queued || operation.state == .running,
              let digest = operation.intentDigest, let cancelOperation else { return }
        Task { @MainActor [weak self] in
            do {
                let response = try await cancelOperation(operation.intentID, digest)
                try Self.validate(response)
                guard response.intentID == operation.intentID, response.intentDigest == digest else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                self?.update(key: key, intentID: response.intentID, digest: response.intentDigest,
                    state: response.state, message: Self.message(for: response.state))
            } catch {
                self?.update(key: key, intentID: operation.intentID, digest: digest,
                    state: "running", message: "Cancellation could not be confirmed; checking owner status…")
            }
        }
    }

    private func launch(key: String, namespace: String, address: String, revision: Int,
                        inputDigest: String, trigger: String,
                        onCompletion: @escaping @MainActor () async -> Void) {
        guard let submitOperation, let startOperation, let statusOperation else {
            operations[key] = .init(key: key, address: address, revision: revision,
                inputDigest: inputDigest, attempt: 0, intentID: "", intentDigest: nil,
                state: .failed, message: "Summary regeneration is unavailable.")
            return
        }
        let attempt = attempts[key, default: 0]
        attempts[key] = attempt + 1
        let intentID = "summary-regen-\(Self.sha256("\(key)\u{0}\(attempt)"))"
        operations[key] = .init(key: key, address: address, revision: revision,
            inputDigest: inputDigest, attempt: attempt, intentID: intentID,
            intentDigest: nil, state: .queued, message: "Queued for the local summary owner…")
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            await self.run(key: key, intentID: intentID, trigger: trigger,
                submit: submitOperation, start: startOperation, status: statusOperation,
                onCompletion: onCompletion)
            self.tasks[key] = nil
        }
        tasks[key] = task
    }

    private func run(key: String, intentID: String, trigger: String, submit: Submit,
                     start: JobAction, status: JobAction,
                     onCompletion: @MainActor () async -> Void) async {
        guard let initial = operations[key] else { return }
        var currentID = intentID
        var currentDigest: String?
        do {
            var job = try await submit(initial.address, initial.revision, initial.inputDigest, intentID, trigger)
            try Self.validate(job)
            currentID = job.intentID
            currentDigest = job.intentDigest
            update(key: key, intentID: currentID, digest: currentDigest, state: job.state,
                message: Self.message(for: job.state))
            if job.state == "preserved" { return }
            let deadline = ContinuousClock.now + .seconds(150)
            while true {
                try Task.checkCancellation()
                switch job.state {
                case "completed":
                    update(key: key, intentID: currentID, digest: currentDigest, state: "completed",
                        message: "Summary regenerated.")
                    await onCompletion()
                    return
                case "failed":
                    update(key: key, intentID: currentID, digest: currentDigest, state: "failed",
                        message: "Regeneration failed. Retry when ready.")
                    return
                case "cancelled":
                    update(key: key, intentID: currentID, digest: currentDigest, state: "cancelled",
                        message: "Regeneration cancelled.")
                    return
                case "preserved":
                    update(key: key, intentID: currentID, digest: currentDigest, state: "preserved",
                        message: "Your selected summary was preserved.")
                    return
                default:
                    guard ContinuousClock.now < deadline else {
                        throw ScarecrowBridgeClientError.commandFailed("Summary regeneration timed out.")
                    }
                }
                try await Task.sleep(for: .milliseconds(250))
                try Task.checkCancellation()
                guard let digest = currentDigest else { throw ScarecrowBridgeClientError.invalidFrame }
                if job.state == "deferred" || job.state == "admitted" {
                    job = try await start(currentID, digest)
                } else {
                    job = try await status(currentID, digest)
                }
                try Self.validate(job)
                guard job.intentID == currentID, job.intentDigest == currentDigest else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                update(key: key, intentID: currentID, digest: currentDigest,
                    state: job.state, message: Self.message(for: job.state))
            }
        } catch is CancellationError {
            if let cancel = cancelOperation { _ = try? await cancel(currentID, currentDigest) }
            update(key: key, intentID: currentID, digest: currentDigest, state: "cancelled",
                message: "Regeneration cancelled.")
        } catch {
            if let cancel = cancelOperation, currentDigest != nil {
                _ = try? await cancel(currentID, currentDigest)
            }
            update(key: key, intentID: currentID, digest: currentDigest, state: "failed",
                message: "Regeneration failed. Retry when ready.")
        }
    }

    private func update(key: String, intentID: String, digest: String?, state: String, message: String) {
        guard var operation = operations[key] else { return }
        operation.intentID = intentID
        operation.intentDigest = digest
        switch state {
        case "completed": operation.state = .completed
        case "failed": operation.state = .failed
        case "cancelled": operation.state = .cancelled
        case "preserved": operation.state = .preserved
        case "running": operation.state = .running
        default: operation.state = .queued
        }
        operation.message = message
        operations[key] = operation
    }

    private static func validate(_ status: ScarecrowSummaryRegenerationJobStatus) throws {
        guard status.kind == "summary_regeneration", isSafeSummaryVersionID(status.intentID),
              ScarecrowHex.isLowercaseSHA256(status.intentDigest),
              ["admitted", "deferred", "running", "completed", "failed", "cancelled", "preserved"].contains(status.state) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
    }

    private static func message(for state: String) -> String {
        switch state {
        case "running": return "Generating summary with the local owner…"
        case "completed": return "Summary regenerated."
        case "failed": return "Regeneration failed. Retry when ready."
        case "cancelled": return "Regeneration cancelled."
        case "preserved": return "Your selected summary was preserved."
        default: return "Queued for the local summary owner…"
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
