import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowRichTranscriptModelTests: XCTestCase {
    private func settle(_ condition: () -> Bool) async {
        for _ in 0..<200 where !condition() { await Task.yield() }
    }
    func testLateResponseCannotCrossLibraryBridgeConnectionOrSelection() async throws {
        let old = try RichTestFixture.context()
        let next = [try RichTestFixture.context(namespace: "other"), try RichTestFixture.context(bridge: "other"),
                    try RichTestFixture.context(connection: 1), try RichTestFixture.context(selection: 1)]
        for fresh in next {
            let model = ScarecrowRecordingRichTranscriptModel()
            var pending: CheckedContinuation<Void, Never>?
            model.configureForTesting(read: { context, _ in
                if context == old { await withCheckedContinuation { pending = $0 } }
                return try RichTestFixture.snapshot(context: context)
            }, connectionRevision: fresh.connectionRevision)
            model.load(old, document: RichTestFixture.document()); await settle { pending != nil }
            model.load(fresh, document: RichTestFixture.document()); await settle { model.snapshot != nil }
            pending?.resume()
            await Task.yield(); await Task.yield()
            XCTAssertEqual(model.snapshot?.context, fresh)
            XCTAssertFalse(model.isLoading)
        }
    }
    func testInvalidationDropsPendingAndFailureIsVisible() async throws {
        let model = ScarecrowRecordingRichTranscriptModel()
        var pending: CheckedContinuation<Void, Never>?
        model.configureForTesting(read: { context, _ in
            await withCheckedContinuation { pending = $0 }
            return try RichTestFixture.snapshot(context: context)
        })
        model.load(try RichTestFixture.context(), document: RichTestFixture.document()); await settle { pending != nil }
        model.invalidate(); pending?.resume(); await Task.yield()
        XCTAssertNil(model.snapshot); XCTAssertNil(model.target); XCTAssertFalse(model.isLoading)
        model.configureForTesting(read: { _, _ in throw ScarecrowRichWire.invalid() })
        model.load(try RichTestFixture.context(), document: RichTestFixture.document()); await settle { model.errorMessage != nil }
        XCTAssertNotNil(model.errorMessage); XCTAssertNil(model.snapshot)
    }
    func testExactAndShiftedJumpButHistoricalAndForeignDocumentNeverJump() async throws {
        for state in ["exact", "shifted", "changed", "deleted", "unavailable"] {
            let model = ScarecrowRecordingRichTranscriptModel()
            let snapshot = try RichTestFixture.snapshot(state: state)
            model.configureForTesting(read: { _, _ in snapshot }); model.load(snapshot.context, document: RichTestFixture.document())
            await settle { model.snapshot != nil }
            XCTAssertEqual(model.select(snapshot.locations[0], document: RichTestFixture.document()), ["exact", "shifted"].contains(state))
            XCTAssertFalse(model.select(snapshot.locations[0], document: RichTestFixture.document(revision: 1)))
            XCTAssertFalse(model.select(snapshot.locations[0], document: RichTestFixture.document(text: "Different text")))
            XCTAssertFalse(model.select(snapshot.locations[0], document: RichTestFixture.document(version: "v2")))
        }
    }
    func testContradictoryExactOrShiftedRowsNeverPublish() async throws {
        for state in ["exact", "shifted"] {
            for attack in 0..<3 {
                let original = try RichTestFixture.snapshot(state: state)
                let artifact = try XCTUnwrap(original.artifact)
                var rows = RichTestFixture.locations(state: state)
                if attack == 1 { rows[0]["entry_source_digest"] = String(repeating: "c", count: 64) }
                if attack == 2 { rows[0]["effective_start"] = 2; rows[0]["effective_end"] = 3 }
                let snapshot = ScarecrowRichSnapshot(context: original.context, envelope: original.envelope,
                    artifact: artifact, locations: try rows.map { try ScarecrowRichLocation($0, artifact: artifact) })
                let document = attack == 0 ? RichTestFixture.document(text: "Contradictory effective text") : RichTestFixture.document()
                let model = ScarecrowRecordingRichTranscriptModel()
                model.configureForTesting(read: { _, _ in snapshot })
                model.load(snapshot.context, document: document)
                await settle { !model.isLoading }
                XCTAssertNil(model.snapshot, "No partial source marks may publish")
                XCTAssertNotNil(model.errorMessage)
                XCTAssertFalse(model.select(snapshot.locations[0], document: document))
                XCTAssertNil(model.target)
            }
        }
    }
    func testReverseIndexKeepsEveryItemAndNavigatesStableIDs() async throws {
        let model = ScarecrowRecordingRichTranscriptModel(), snapshot = try RichTestFixture.snapshot()
        model.configureForTesting(read: { _, _ in snapshot }); model.load(snapshot.context, document: RichTestFixture.document())
        await settle { model.snapshot != nil }
        XCTAssertEqual(model.items(for: "line_1").map(\.id), ["fact", "point", "task"])
        model.select(snapshot.artifact!.items[0]); XCTAssertEqual(model.target, "rich.item.fact")
        model.select(snapshot.artifact!.items[2]); XCTAssertEqual(model.target, "rich.task.task")
        XCTAssertTrue(model.select(snapshot.locations[0], document: RichTestFixture.document()))
        XCTAssertEqual(model.target, "rich.transcript.line_1"); XCTAssertEqual(model.highlightedRange, 1..<2)
    }
    func testWholeTaskListRejectsChangedOrderTextOwnerDoneAndExtraRows() throws {
        var first = RichTestFixture.rows[2], second = RichTestFixture.rows[2]
        second["item_id"] = "task_two"; second["text"] = "Other *wording*"
        first["done"] = true
        let artifact = try ScarecrowRichArtifact(RichTestFixture.artifactData(rows: [first, second]))
        let rows = ScarecrowTaskRows.rows(summary: artifact.rendered.text)
        XCTAssertTrue(ScarecrowRecordingDetailViewModel.richTasksMatch(artifact.items, rows: rows))
        XCTAssertFalse(ScarecrowRecordingDetailViewModel.richTasksMatch(artifact.items, rows: Array(rows.reversed())))
        for field in 0..<4 {
            var changed = rows
            if field == 0 { changed[0].text += " changed" }
            if field == 1 { changed[0].owner = "Other" }
            if field == 2 { changed[0].done.toggle() }
            if field == 3 { changed.append(rows[0]) }
            XCTAssertFalse(ScarecrowRecordingDetailViewModel.richTasksMatch(artifact.items, rows: changed))
        }
    }
    func testTaskAttachmentRequiresWholeListOrderAndFieldsAndDraftsSuspend() async throws {
        let doc = RichTestFixture.document()
        let list = ScarecrowSummaryVersionList(recordingID: doc.sessionID, revision: 0, inputDigest: RichTestFixture.hash,
            selectedVersionID: "v1", listDigest: RichTestFixture.hash, versions: [RichTestFixture.version], legacyProvenanceUnknown: false)
        let detail = ScarecrowRecordingDetailViewModel(load: { _ in doc }, edit: { _, _, _, _, _ in throw ScarecrowRichWire.invalid() },
            undo: { _, _, _ in throw ScarecrowRichWire.invalid() }, summaryList: { _, _, _ in list },
            inlineOperation: { _ in throw ScarecrowRichWire.invalid() })
        await detail.select(ScarecrowRecordingDetailTests.row("synthetic"))
        detail.richTranscript.configureForTesting(read: { context, _ in try RichTestFixture.snapshot(context: context) })
        detail.refreshRichTranscript(); await settle { detail.richTranscript.snapshot != nil }
        XCTAssertEqual(detail.verifiedTaskItem(0)?.id, "task")
        detail.navigateRichItem(try XCTUnwrap(detail.verifiedRichArtifact?.items.first)); XCTAssertEqual(detail.selectedTab, "Summary")
        detail.beginTaskRows()
        XCTAssertNil(detail.verifiedTaskItem(0)); XCTAssertNil(detail.verifiedRichArtifact)
        await detail.escapeInline()
        detail.richTranscript.invalidate()
    }
}
