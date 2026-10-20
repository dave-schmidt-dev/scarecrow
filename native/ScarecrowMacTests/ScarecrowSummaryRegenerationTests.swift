import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowSummaryRegenerationTests: XCTestCase {
    typealias Store = ScarecrowRecordingInlineEditingTests.Store

    @MainActor
    private final class Harness {
        var submissions: [(String, Int, String, String, String)] = []
        var state = "completed"
        var statusPolls = 0

        func configure(_ coordinator: ScarecrowSummaryRegenerationCoordinator) {
            coordinator.configureOperations(submit: { address, revision, digest, intent, trigger in
                self.submissions.append((address, revision, digest, intent, trigger))
                return self.status(intent, digest: String(repeating: "c", count: 64), state: self.state)
            }, start: { intent, digest in
                self.statusPolls += 1
                return self.status(intent, digest: digest, state: self.state)
            }, status: { intent, digest in
                self.statusPolls += 1
                return self.status(intent, digest: digest, state: self.state)
            }, cancel: { intent, digest in
                self.status(intent, digest: digest ?? String(repeating: "c", count: 64), state: "cancelled")
            })
        }

        private func status(_ intent: String, digest: String, state: String) -> ScarecrowSummaryRegenerationJobStatus {
            .init(intentID: intent, intentDigest: digest, kind: "summary_regeneration", state: state, error: nil)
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
}
