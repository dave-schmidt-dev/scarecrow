import Foundation
@_spi(Testing) @testable import ScarecrowiOS
@testable import ScarecrowShared
import XCTest

/// CLEAR review 2026-10-07 (iPhone): failed metadata saves keep the draft (CLEAR-1),
/// pairing removal needs confirmation (CLEAR-2), and the live transcript keeps a
/// reader's position (CLEAR-3).
@MainActor
final class ScarecrowiOSClearReviewTests: XCTestCase {
    private let sessionID = "00000000-0000-4000-8000-0000000000c1"

    /// Library-backed uploader whose metadata saves follow a script and can be held in flight.
    final class MetadataUploader: @unchecked Sendable, ScarecrowiOSUploadProviding {
        var canAttemptAutomaticDelivery = false
        var rows: [ScarecrowRecordingLibraryRecord]
        var failures: [Error] = []
        var holdNextSave = false
        private(set) var renames: [String?] = []
        private(set) var detailEdits: [String?] = []
        private var held: CheckedContinuation<Void, Never>?

        init(rows: [ScarecrowRecordingLibraryRecord]) { self.rows = rows }

        var isHoldingSave: Bool { held != nil }

        func releaseHeldSave() {
            held?.resume()
            held = nil
        }

        func upload(
            sessionID: String, createdAt: Date, audioURL: URL, manifestURL: URL,
            byteCount: Int64, audioSHA256: String,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
        ) async throws -> ScarecrowUploadResult {
            throw ScarecrowCloudError.transport("not used")
        }

        func recordingLibraryRecords() async throws -> [ScarecrowRecordingLibraryRecord]? { rows }

        func renameRecording(sessionID: String, title: String?) async throws {
            renames.append(title)
            try await finishSave()
            update(sessionID) { $0.displayTitle = title }
        }

        func editRecordingDetails(sessionID: String, details: String?) async throws {
            detailEdits.append(details)
            try await finishSave()
            update(sessionID) { $0.details = details }
        }

        private func finishSave() async throws {
            if holdNextSave {
                holdNextSave = false
                await withCheckedContinuation { held = $0 }
            }
            if !failures.isEmpty { throw failures.removeFirst() }
        }

        private func update(_ sessionID: String, _ change: (inout ScarecrowRecordingLibraryRecord) -> Void) {
            guard let index = rows.firstIndex(where: { $0.sessionID == sessionID }) else { return }
            change(&rows[index])
        }
    }

    private func makeFixture() async throws -> (ScarecrowiOSViewModel, MetadataUploader, ScarecrowRecordingCatalogItem) {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        let uploader = MetadataUploader(rows: [
            ScarecrowRecordingLibraryRecord(
                sessionID: sessionID, createdAt: Date(timeIntervalSince1970: 1_000),
                audioByteCount: 4, audioSHA256: String(repeating: "a", count: 64),
                displayTitle: "Old name", details: "Old details", hasVerifiedIPhoneAsset: true)
        ])
        let model = ScarecrowiOSViewModel(
            account: ScarecrowiOSTests.Account(.available),
            microphone: ScarecrowiOSTests.Microphone(.authorized),
            recorderFactory: ScarecrowiOSTests.RecorderFactory(),
            uploader: uploader,
            fileDirectory: root.appendingPathComponent("Captures", isDirectory: true))
        await model.refreshRecordings()
        let recording = try XCTUnwrap(model.recordings.first)
        return (model, uploader, recording)
    }

    // MARK: - CLEAR-1

    func testFailedRenameKeepsTheExactDraftOpenAndRetryCommitsOnceBeforeClosing() async throws {
        let (model, uploader, recording) = try await makeFixture()
        let editor = ScarecrowRecordingMetadataEditor()
        editor.begin(recording, field: .title)
        XCTAssertEqual(editor.draft, "Old name")
        let draft = "  Vendor call — Café 😀  "
        editor.draft = draft
        uploader.failures = [ScarecrowRecordingLibraryError.assetUnavailable(sessionID)]

        let failed = await editor.save(using: model)
        XCTAssertFalse(failed)
        XCTAssertEqual(editor.target?.recording.sessionID, sessionID, "A failed save must leave the editor open")
        XCTAssertEqual(editor.target?.field, .title)
        XCTAssertEqual(editor.draft, draft, "A failed save must keep the exact draft")
        XCTAssertEqual(editor.errorMessage, ScarecrowRecordingMetadataEditor.failureMessage(for: .title))
        XCTAssertFalse(editor.isSaving)
        XCTAssertEqual(model.recordingCatalogState, .available, "A refused save must not hide the catalog")
        XCTAssertEqual(model.recordings.first?.displayTitle, "Old name")

        let retried = await editor.save(using: model)
        XCTAssertTrue(retried)
        XCTAssertEqual(uploader.renames, [draft, draft])
        XCTAssertFalse(editor.isPresented)
        XCTAssertEqual(editor.draft, "")
        XCTAssertNil(editor.errorMessage)
        XCTAssertEqual(model.recordings.first?.displayTitle, draft)
    }

    func testFailedDetailsSaveKeepsTheDraftAndRetrySucceeds() async throws {
        let (model, uploader, recording) = try await makeFixture()
        let editor = ScarecrowRecordingMetadataEditor()
        editor.begin(recording, field: .details)
        XCTAssertEqual(editor.draft, "Old details")
        editor.draft = "Follow up with procurement\nby Friday"
        uploader.failures = [ScarecrowRecordingLibraryError.assetUnavailable(sessionID)]

        let failed = await editor.save(using: model)
        XCTAssertFalse(failed)
        XCTAssertTrue(editor.isPresented)
        XCTAssertEqual(editor.draft, "Follow up with procurement\nby Friday")
        XCTAssertEqual(editor.errorMessage, ScarecrowRecordingMetadataEditor.failureMessage(for: .details))

        let retried = await editor.save(using: model)
        XCTAssertTrue(retried)
        XCTAssertEqual(uploader.detailEdits.count, 2)
        XCTAssertFalse(editor.isPresented)
        XCTAssertEqual(model.recordings.first?.details, "Follow up with procurement\nby Friday")
    }

    func testRepeatedSaveWhileInFlightSubmitsOnceAndClosesOnlyAfterConfirmation() async throws {
        let (model, uploader, recording) = try await makeFixture()
        let editor = ScarecrowRecordingMetadataEditor()
        editor.begin(recording, field: .title)
        editor.draft = "Board review"
        uploader.holdNextSave = true

        let first = Task { await editor.save(using: model) }
        while !uploader.isHoldingSave { await Task.yield() }
        XCTAssertTrue(editor.isSaving)
        XCTAssertTrue(editor.isPresented, "The editor must stay open until the save is confirmed")

        let repeated = await editor.save(using: model)
        XCTAssertFalse(repeated)
        XCTAssertEqual(uploader.renames, ["Board review"], "A second tap while saving must not submit again")

        uploader.releaseHeldSave()
        let saved = await first.value
        XCTAssertTrue(saved)
        XCTAssertEqual(uploader.renames, ["Board review"])
        XCTAssertFalse(editor.isPresented)
        XCTAssertFalse(editor.isSaving)
    }

    func testCancelledEditorIgnoresALateSaveResult() async throws {
        let (model, uploader, recording) = try await makeFixture()
        let editor = ScarecrowRecordingMetadataEditor()
        editor.begin(recording, field: .title)
        editor.draft = "First"
        uploader.holdNextSave = true
        uploader.failures = [ScarecrowRecordingLibraryError.assetUnavailable(sessionID)]
        let first = Task { await editor.save(using: model) }
        while !uploader.isHoldingSave { await Task.yield() }

        editor.close()
        editor.begin(recording, field: .details)
        editor.draft = "Second sheet"
        uploader.releaseHeldSave()
        _ = await first.value

        XCTAssertEqual(editor.target?.field, .details)
        XCTAssertEqual(editor.draft, "Second sheet")
        XCTAssertNil(editor.errorMessage, "An earlier sheet's failure must not appear in the next one")
        XCTAssertFalse(editor.isSaving)
    }

    // MARK: - CLEAR-2

    func testPairingRemovalCancelKeepsThePairAndConfirmRemovesExactlyOnce() {
        for action in [ScarecrowPairingRemoval.rePair, .forget] {
            var pending: ScarecrowPairingRemoval? = action
            var calls: [String] = []
            let rePair = { calls.append("forget"); calls.append("startPairing") }
            let forget = { calls.append("forget") }

            ScarecrowPairingRemoval.resolve(&pending, confirmed: false, rePair: rePair, forget: forget)
            XCTAssertNil(pending)
            XCTAssertEqual(calls, [], "Cancel must keep the saved pairing")
            // A stale confirmation after Cancel stays effect-free.
            ScarecrowPairingRemoval.resolve(&pending, confirmed: true, rePair: rePair, forget: forget)
            XCTAssertEqual(calls, [])

            pending = action
            ScarecrowPairingRemoval.resolve(&pending, confirmed: true, rePair: rePair, forget: forget)
            XCTAssertNil(pending)
            let expected = action == .rePair ? ["forget", "startPairing"] : ["forget"]
            XCTAssertEqual(calls, expected)
            // A repeated confirmation tap cannot remove twice.
            ScarecrowPairingRemoval.resolve(&pending, confirmed: true, rePair: rePair, forget: forget)
            XCTAssertEqual(calls, expected)
        }
    }

    // MARK: - CLEAR-3

    func testAppendWhileFollowingScrollsToTheLiveEdge() {
        var follow = ScarecrowLiveTranscriptFollow()
        XCTAssertTrue(follow.isFollowing)
        // Appended text grows the content past the viewport without any reader input.
        follow.liveEdgeChanged(atLiveEdge: false)
        XCTAssertTrue(follow.transcriptChanged(isEmpty: false))
        XCTAssertTrue(follow.isFollowing)
    }

    func testScrollingAwayKeepsTheReadersPositionThroughAppends() {
        var follow = ScarecrowLiveTranscriptFollow()
        follow.scrollInteractionChanged(userIsScrolling: true)
        follow.liveEdgeChanged(atLiveEdge: false)
        follow.scrollInteractionChanged(userIsScrolling: false)
        XCTAssertFalse(follow.isFollowing)
        for _ in 0..<3 {
            follow.liveEdgeChanged(atLiveEdge: false)
            XCTAssertFalse(follow.transcriptChanged(isEmpty: false), "Appends must not move a reader who scrolled away")
        }
        // Short content can sit at the edge without the reader returning; that alone does not resume.
        follow.liveEdgeChanged(atLiveEdge: true)
        XCTAssertFalse(follow.isFollowing)
    }

    func testJumpToLatestOrScrollingBackRestoresFollowing() {
        var follow = ScarecrowLiveTranscriptFollow()
        follow.scrollInteractionChanged(userIsScrolling: true)
        follow.liveEdgeChanged(atLiveEdge: false)
        follow.scrollInteractionChanged(userIsScrolling: false)
        follow.jumpToLatest()
        XCTAssertTrue(follow.isFollowing)
        XCTAssertTrue(follow.transcriptChanged(isEmpty: false))

        follow.scrollInteractionChanged(userIsScrolling: true)
        follow.liveEdgeChanged(atLiveEdge: false)
        XCTAssertFalse(follow.isFollowing)
        follow.liveEdgeChanged(atLiveEdge: true)
        XCTAssertTrue(follow.isFollowing, "Scrolling back to the live edge resumes following")
    }

    func testNewCaptureStartsFollowing() {
        var follow = ScarecrowLiveTranscriptFollow()
        follow.scrollInteractionChanged(userIsScrolling: true)
        follow.liveEdgeChanged(atLiveEdge: false)
        follow.scrollInteractionChanged(userIsScrolling: false)
        XCTAssertTrue(follow.transcriptChanged(isEmpty: true))
        XCTAssertTrue(follow.transcriptChanged(isEmpty: false))
    }

    func testLiveEdgeTolerance() {
        XCTAssertTrue(ScarecrowLiveTranscriptFollow.isAtLiveEdge(contentHeight: 1_000, visibleMaxY: 1_000))
        XCTAssertTrue(ScarecrowLiveTranscriptFollow.isAtLiveEdge(contentHeight: 1_000, visibleMaxY: 980))
        XCTAssertFalse(ScarecrowLiveTranscriptFollow.isAtLiveEdge(contentHeight: 1_000, visibleMaxY: 900))
        XCTAssertTrue(ScarecrowLiveTranscriptFollow.isAtLiveEdge(contentHeight: 120, visibleMaxY: 400),
                      "Content shorter than the viewport is at the live edge")
    }
}
