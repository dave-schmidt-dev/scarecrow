import AppKit
import Foundation
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowSummaryRegenerationTests: XCTestCase {
    typealias Store = ScarecrowRecordingInlineEditingTests.Store

    @MainActor
    private final class Harness {
        var submissions: [(String, Int, String, String, String)] = []
        var submittedIDs: [String] = []
        var startedIDs: [String] = []
        var statusIDs: [String] = []
        var cancelledIDs: [String] = []
        var state = "completed"
        var statusPolls = 0
        var submitHandler: ScarecrowSummaryRegenerationCoordinator.Submit?
        var startHandler: ScarecrowSummaryRegenerationCoordinator.JobAction?
        var statusHandler: ScarecrowSummaryRegenerationCoordinator.JobAction?
        var cancelHandler: ScarecrowSummaryRegenerationCoordinator.Cancel?
        var onStatus: ((String, Int) -> Void)?
        var onCancel: ((String) -> Void)?

        func configure(_ coordinator: ScarecrowSummaryRegenerationCoordinator) {
            coordinator.configureOperations(submit: { address, revision, digest, intent, trigger in
                self.submissions.append((address, revision, digest, intent, trigger))
                self.submittedIDs.append(intent)
                if let handler = self.submitHandler {
                    return try await handler(address, revision, digest, intent, trigger)
                }
                return self.status(intent, digest: String(repeating: "c", count: 64), state: self.state)
            }, start: { intent, digest in
                self.statusPolls += 1
                self.startedIDs.append(intent)
                if let handler = self.startHandler { return try await handler(intent, digest) }
                return self.status(intent, digest: digest, state: self.state)
            }, status: { intent, digest in
                self.statusPolls += 1
                self.statusIDs.append(intent)
                self.onStatus?(intent, self.statusPolls)
                if let handler = self.statusHandler { return try await handler(intent, digest) }
                return self.status(intent, digest: digest, state: self.state)
            }, cancel: { intent, digest in
                self.cancelledIDs.append(intent)
                self.onCancel?(intent)
                if let handler = self.cancelHandler { return try await handler(intent, digest) }
                return self.status(intent, digest: digest, state: "cancelled")
            })
        }

        func status(_ intent: String, digest: String, state: String,
                    ownerID: String? = nil) -> ScarecrowSummaryRegenerationJobStatus {
            .init(intentID: ownerID ?? intent, intentDigest: digest,
                  kind: "summary_regeneration", state: state, error: nil)
        }
    }

    private func waitUntil(_ condition: () -> Bool) async {
        for _ in 0..<200 where !condition() { await Task.yield() }
    }

    func testVerifiedTranscriptSealStartsOneCoalescedOperation() async {
        let coordinator = ScarecrowSummaryRegenerationCoordinator()
        let harness = Harness(); harness.state = "preserved"; harness.configure(coordinator)
        let digest = String(repeating: "b", count: 64)
        coordinator.verifiedTranscriptSeal(address: "recording", revision: 3, inputDigest: digest) {}
        coordinator.verifiedTranscriptSeal(address: "recording", revision: 3, inputDigest: digest) {}
        await waitUntil { harness.submissions.count == 1 }
        XCTAssertEqual(harness.submissions.count, 1)
        XCTAssertEqual(harness.submissions.first?.4, "sealed_transcript")
        let operation = coordinator.operation(namespace: "synthetic", address: "recording", revision: 3, inputDigest: digest)
        XCTAssertEqual(operation?.state, .preserved)
        XCTAssertEqual(operation?.message, "Your selected summary was preserved.")
    }

    func testSaveCancelAndNonTranscriptSealDoNotRegenerate() async {
        let store = Store(), model = store.model(), harness = Harness()
        harness.configure(model.summaryRegeneration)
        await model.select(store.row)
        model.beginInline(kind: "transcript", text: "Original", entry: model.entries[0])
        model.setInlineText("Saved but not sealed")
        await model.flushInline()
        await model.cancelInlineTransaction()
        model.beginInline(kind: "summary", text: store.summary)
        model.setInlineText("Human summary")
        await model.flushInline(seal: true)
        await Task.yield()
        XCTAssertTrue(harness.submissions.isEmpty)
        XCTAssertEqual(store.receipts.count, 1)
        XCTAssertEqual(store.receipts.first?.action, "human_summary")
    }

    func testSealedTranscriptUsesReloadedInputAndSurvivesSelectionChange() async {
        let store = Store(), model = store.model(), harness = Harness()
        harness.state = "deferred"
        harness.configure(model.summaryRegeneration)
        await model.select(store.row)
        model.beginInline(kind: "transcript", text: "Original", entry: model.entries[0])
        model.setInlineText("Corrected words")
        await model.flushInline(seal: true)
        await waitUntil { harness.submissions.count == 1 }
        XCTAssertEqual(harness.submissions.first?.0, store.row.canonicalDirectoryName)
        XCTAssertEqual(harness.submissions.first?.1, store.revision)
        XCTAssertEqual(harness.submissions.first?.2, store.input)
        let operation = model.summaryRegeneration.operation(namespace: "synthetic",
            address: store.row.canonicalDirectoryName, revision: store.revision, inputDigest: store.input)
        XCTAssertNotNil(operation)
        let other = ScarecrowRecordingDetailTests.row("other")
        await model.select(other)
        XCTAssertNotNil(model.summaryRegeneration.operation(namespace: "synthetic",
            address: store.row.canonicalDirectoryName, revision: store.revision, inputDigest: store.input))
        model.summaryRegeneration.cancel(namespace: "synthetic", address: store.row.canonicalDirectoryName,
            revision: store.revision, inputDigest: store.input)
    }

    func testFailureKeepsHumanSelectionAndRequiresExplicitRetry() async {
        let store = Store(), model = store.model(), harness = Harness()
        store.selectedVersion = "human-summary"
        harness.state = "failed"
        harness.configure(model.summaryRegeneration)
        await model.select(store.row)
        let selected = model.document?.selectedSummaryVersionID
        model.regenerateSummaryExplicitly()
        await waitUntil {
            model.summaryRegeneration.operation(namespace: "synthetic", address: store.row.canonicalDirectoryName,
                revision: store.revision, inputDigest: store.input)?.state == .failed
        }
        XCTAssertEqual(model.document?.selectedSummaryVersionID, selected)
        XCTAssertEqual(harness.submissions.count, 1)
        XCTAssertEqual(harness.submissions.first?.4, "explicit")
    }

    func testLostSubmitRecoversCoalescedOwnerAndKnownChecksAreReadOnly() async {
        let coordinator = ScarecrowSummaryRegenerationCoordinator()
        let harness = Harness(); harness.configure(coordinator)
        let inputDigest = String(repeating: "b", count: 64)
        let ownerDigest = String(repeating: "e", count: 64)
        var submitCalls = 0
        harness.submitHandler = { _, _, _, intent, _ in
            submitCalls += 1
            if submitCalls == 1 { throw CancellationError() }
            return harness.status("shared-owner", digest: ownerDigest, state: "deferred")
        }
        harness.statusHandler = { intent, digest in
            XCTAssertEqual(intent, "shared-owner")
            XCTAssertEqual(digest, ownerDigest)
            return harness.status(intent, digest: digest, state: "deferred")
        }
        harness.startHandler = { intent, digest in
            harness.status(intent, digest: digest, state: "failed")
        }
        var refreshes = 0
        coordinator.regenerateExplicitly(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest) { refreshes += 1 }
        await waitUntil {
            coordinator.operation(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest)?.state == .unknown
        }
        XCTAssertEqual(coordinator.operation(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)?.state, .unknown)
        let originalID = harness.submittedIDs.first
        XCTAssertNotNil(originalID)

        coordinator.checkStatus(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)
        await waitUntil {
            let operation = coordinator.operation(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest)
            return operation?.state == .unknown && operation?.intentID == "shared-owner"
                && operation?.ownerState == "deferred"
        }
        XCTAssertEqual(coordinator.operation(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)?.ownerState, "deferred")
        XCTAssertEqual(harness.submittedIDs.count, 2)
        XCTAssertEqual(harness.submittedIDs.last, originalID)

        coordinator.checkStatus(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)
        await waitUntil { harness.statusIDs.count == 1 }
        XCTAssertEqual(harness.submittedIDs.count, 2)
        XCTAssertEqual(harness.statusIDs, ["shared-owner"])

        coordinator.resume(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)
        await waitUntil {
            coordinator.operation(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest)?.state == .failed
        }
        XCTAssertEqual(harness.startedIDs, ["shared-owner"])
        XCTAssertEqual(harness.submittedIDs.count, 2)
        XCTAssertEqual(refreshes, 0)
    }

    func testLostPollUsesVerifiedCompletionOnceAndRejectsMismatchedCancellation() async {
        let inputDigest = String(repeating: "b", count: 64)
        for mismatch in [false, true] {
            let coordinator = ScarecrowSummaryRegenerationCoordinator()
            let harness = Harness(); harness.configure(coordinator)
            harness.submitHandler = { _, _, digest, intent, _ in
                harness.status(intent, digest: digest, state: "running")
            }
            let pollEntered = expectation(description: "poll request starts")
            let cancellationEntered = expectation(description: "cancellation request starts")
            harness.onStatus = { _, count in if count == 1 { pollEntered.fulfill() } }
            harness.onCancel = { _ in cancellationEntered.fulfill() }
            harness.statusHandler = { _, _ in throw CancellationError() }
            harness.cancelHandler = { intent, digest in
                harness.status(mismatch ? "other-owner" : intent,
                    digest: digest, state: "completed")
            }
            var refreshes = 0
            let refreshed = mismatch ? nil : expectation(description: "matching completion refreshes once")
            coordinator.regenerateExplicitly(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest) {
                    refreshes += 1
                    refreshed?.fulfill()
                }
            await fulfillment(of: [pollEntered], timeout: 3)
            await fulfillment(of: [cancellationEntered], timeout: 3)

            if mismatch {
                await waitUntil {
                    coordinator.operation(namespace: "synthetic", address: "recording",
                        revision: 3, inputDigest: inputDigest)?.state == .unknown
                }
                XCTAssertEqual(coordinator.operation(namespace: "synthetic", address: "recording",
                    revision: 3, inputDigest: inputDigest)?.state, .unknown)
                XCTAssertEqual(refreshes, 0)
                XCTAssertNil(coordinator.operation(namespace: "synthetic", address: "recording",
                    revision: 3, inputDigest: inputDigest)?.ownerState)
            } else {
                if let refreshed { await fulfillment(of: [refreshed], timeout: 3) }
                await waitUntil {
                    coordinator.operation(namespace: "synthetic", address: "recording",
                        revision: 3, inputDigest: inputDigest)?.state == .completed
                }
                XCTAssertEqual(refreshes, 1)
            }
            XCTAssertEqual(harness.cancelledIDs.count, 1)
        }
    }

    func testFreshExplicitAttemptGetsNewIDAfterCoordinatorRecreation() async {
        let inputDigest = String(repeating: "b", count: 64)
        let harness = Harness(); harness.state = "cancelled"
        let first = ScarecrowSummaryRegenerationCoordinator(); harness.configure(first)
        first.regenerateExplicitly(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest) {}
        await waitUntil {
            first.operation(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest)?.state == .cancelled
        }
        XCTAssertEqual(first.operation(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)?.state, .cancelled)
        let firstID = harness.submittedIDs.first

        let recreated = ScarecrowSummaryRegenerationCoordinator(); harness.configure(recreated)
        recreated.regenerateExplicitly(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest) {}
        await waitUntil {
            recreated.operation(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest)?.state == .cancelled
        }
        XCTAssertEqual(recreated.operation(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)?.state, .cancelled)
        XCTAssertEqual(harness.submittedIDs.count, 2)
        XCTAssertNotEqual(harness.submittedIDs.last, firstID)
    }

    func testLatePollFailureCannotCancelAfterFreshStatusCheck() async {
        let coordinator = ScarecrowSummaryRegenerationCoordinator()
        let harness = Harness(); harness.configure(coordinator)
        let inputDigest = String(repeating: "b", count: 64)
        let oldPollEntered = expectation(description: "old poll is waiting for owner")
        let recoveredPollEntered = expectation(description: "recovered owner keeps polling")
        var oldPoll: CheckedContinuation<ScarecrowSummaryRegenerationJobStatus, Error>?
        var cancelCalls = 0
        harness.submitHandler = { _, _, digest, intent, _ in
            harness.status(intent, digest: digest, state: "running")
        }
        harness.statusHandler = { intent, digest in
            if harness.statusIDs.count == 1 {
                return try await withCheckedThrowingContinuation { continuation in
                    oldPoll = continuation
                    oldPollEntered.fulfill()
                }
            }
            return harness.status(intent, digest: digest, state: "running")
        }
        harness.onStatus = { _, count in
            if count == 3 { recoveredPollEntered.fulfill() }
        }
        harness.cancelHandler = { intent, digest in
            cancelCalls += 1
            if cancelCalls == 1 { throw CancellationError() }
            return harness.status(intent, digest: digest, state: "cancelled")
        }
        let cancelEntered = expectation(description: "first cancellation fails")
        harness.onCancel = { _ in
            if harness.cancelledIDs.count == 1 { cancelEntered.fulfill() }
        }
        coordinator.regenerateExplicitly(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest) {}
        await fulfillment(of: [oldPollEntered], timeout: 3)

        coordinator.cancel(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)
        await fulfillment(of: [cancelEntered], timeout: 3)
        await waitUntil {
            coordinator.operation(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest)?.state == .unknown
        }
        coordinator.checkStatus(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)
        await waitUntil {
            coordinator.operation(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest)?.state == .running
        }
        oldPoll?.resume(throwing: CancellationError())
        await fulfillment(of: [recoveredPollEntered], timeout: 3)
        XCTAssertEqual(harness.cancelledIDs.count, 1)
        XCTAssertEqual(coordinator.operation(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)?.state, .running)
        coordinator.cancel(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)
        await waitUntil {
            coordinator.operation(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest)?.state == .cancelled
        }
        XCTAssertEqual(coordinator.operation(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)?.state, .cancelled)
        XCTAssertEqual(harness.cancelledIDs.count, 2)
    }

    func testDelayedStartAfterUnconfirmedCancelCannotReplaceFreshQueuedStatus() async {
        let coordinator = ScarecrowSummaryRegenerationCoordinator()
        let harness = Harness(); harness.state = "deferred"; harness.configure(coordinator)
        let inputDigest = String(repeating: "b", count: 64)
        let startEntered = expectation(description: "deferred start waits for the fake owner")
        var delayedStart: CheckedContinuation<ScarecrowSummaryRegenerationJobStatus, Error>?
        harness.startHandler = { _, _ in
            try await withCheckedThrowingContinuation { continuation in
                delayedStart = continuation
                startEntered.fulfill()
            }
        }
        harness.statusHandler = { intent, digest in
            harness.status(intent, digest: digest, state: "deferred")
        }
        harness.cancelHandler = { intent, digest in
            harness.status(intent, digest: digest, state: "deferred")
        }

        let key = ScarecrowSummaryRegenerationCoordinator.operationKey(
            namespace: "synthetic", address: "recording", revision: 3,
            inputDigest: inputDigest)
        coordinator.regenerateExplicitly(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest) {}
        await fulfillment(of: [startEntered], timeout: 3)

        coordinator.cancel(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)
        await waitUntil {
            coordinator.operations[key]?.state == .unknown
        }
        XCTAssertEqual(coordinator.operations[key]?.state, .unknown)
        XCTAssertNil(coordinator.operations[key]?.ownerState,
            "An unconfirmed cancellation should leave Check status available.")

        coordinator.checkStatus(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)
        await waitUntil {
            coordinator.operations[key]?.state == .unknown
                && coordinator.operations[key]?.ownerState == "deferred"
        }
        XCTAssertEqual(coordinator.operations[key]?.ownerState, "deferred")

        delayedStart?.resume(returning: harness.status(
            harness.startedIDs[0], digest: String(repeating: "c", count: 64), state: "running"))
        for _ in 0..<20 { await Task.yield() }
        XCTAssertEqual(coordinator.operations[key]?.state, .unknown)
        XCTAssertEqual(coordinator.operations[key]?.ownerState, "deferred")

        harness.startHandler = { intent, digest in
            harness.status(intent, digest: digest, state: "failed")
        }
        coordinator.resume(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)
        await waitUntil { coordinator.operations[key]?.state == .failed }
        XCTAssertEqual(coordinator.operations[key]?.state, .failed)
        XCTAssertEqual(harness.startedIDs.count, 2)
    }

    func testUnknownActionsExplainRetryResumeAndStatusChecks() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let coordinator = ScarecrowSummaryRegenerationCoordinator()
        let harness = Harness(); harness.configure(coordinator)
        let inputDigest = String(repeating: "b", count: 64)
        let ownerDigest = String(repeating: "e", count: 64)
        var submitCalls = 0
        harness.submitHandler = { _, _, _, _, _ in
            submitCalls += 1
            if submitCalls == 1 { throw CancellationError() }
            return harness.status("shared-owner", digest: ownerDigest, state: "deferred")
        }
        harness.startHandler = { intent, digest in
            harness.status(intent, digest: digest, state: "running")
        }
        harness.statusHandler = { intent, digest in
            harness.status(intent, digest: digest, state: "deferred")
        }
        harness.cancelHandler = { intent, digest in
            harness.status(intent, digest: digest, state: "deferred")
        }
        coordinator.regenerateExplicitly(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest) {}
        await waitUntil {
            coordinator.operation(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest)?.state == .unknown
        }
        XCTAssertEqual(coordinator.operation(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)?.state, .unknown)
        XCTAssertNil(coordinator.operation(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)?.intentDigest)

        let bounds = NSRect(x: 0, y: 0, width: 620, height: 90)
        let window = NSWindow(contentRect: bounds, styleMask: [.borderless],
            backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        let root = ScarecrowSummaryRegenerationStatus(coordinator: coordinator,
            namespace: "synthetic", address: "recording", revision: 3,
            inputDigest: inputDigest, offersRegenerate: false,
            regenerate: {}, cancel: {})
        let host = NSHostingView(rootView: AnyView(root))
        host.frame = bounds
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        await ScarecrowHostingAccessibility.drain(host)

        func buttonName(_ button: NSObject) -> String? {
            ["AXLabel", "AXTitle"].compactMap {
                ScarecrowHostingAccessibility.value(button, $0) as? String
            }.first { !$0.isEmpty }
        }

        let retryElement = await ScarecrowHostingAccessibility.element(
            "scarecrow.summaryRegeneration.retryRequest", in: host)
        let retryRequest = try XCTUnwrap(retryElement)
        XCTAssertEqual(buttonName(retryRequest), "Retry request")
        XCTAssertTrue(ScarecrowHostingAccessibility.performPress(retryRequest) ?? false)
        await waitUntil {
            coordinator.operation(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest)?.ownerState == "deferred"
        }
        XCTAssertEqual(coordinator.operation(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)?.state, .unknown)
        XCTAssertEqual(harness.submittedIDs.count, 2)
        XCTAssertEqual(harness.submittedIDs[0], harness.submittedIDs[1])

        await ScarecrowHostingAccessibility.drain(host)
        let resumeElement = await ScarecrowHostingAccessibility.element(
            "scarecrow.summaryRegeneration.resume", in: host)
        let resume = try XCTUnwrap(resumeElement)
        XCTAssertEqual(buttonName(resume), "Resume summary")
        XCTAssertTrue(ScarecrowHostingAccessibility.performPress(resume) ?? false)
        await waitUntil {
            coordinator.operation(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest)?.state == .running
        }
        XCTAssertEqual(coordinator.operation(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)?.state, .running)
        coordinator.cancel(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)
        await waitUntil {
            coordinator.operation(namespace: "synthetic", address: "recording",
                revision: 3, inputDigest: inputDigest)?.state == .unknown
                && coordinator.operation(namespace: "synthetic", address: "recording",
                    revision: 3, inputDigest: inputDigest)?.ownerState == nil
        }
        XCTAssertEqual(coordinator.operation(namespace: "synthetic", address: "recording",
            revision: 3, inputDigest: inputDigest)?.state, .unknown)
        await ScarecrowHostingAccessibility.drain(host)
        let checkStatusElement = await ScarecrowHostingAccessibility.element(
            "scarecrow.summaryRegeneration.checkStatus", in: host)
        let checkStatus = try XCTUnwrap(checkStatusElement)
        XCTAssertEqual(buttonName(checkStatus), "Check status")
        let priorStatusCount = harness.statusIDs.count
        XCTAssertTrue(ScarecrowHostingAccessibility.performPress(checkStatus) ?? false)
        await waitUntil { harness.statusIDs.count == priorStatusCount + 1 }
        XCTAssertEqual(harness.statusIDs.count, priorStatusCount + 1)
        XCTAssertEqual(harness.statusIDs.last, "shared-owner")
        XCTAssertEqual(harness.submittedIDs.count, 2)
    }
}
