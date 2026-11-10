import CryptoKit
import Foundation
@testable @_spi(Testing) import ScarecrowShared
import XCTest
@_spi(Testing) import ScarecrowiOS

@MainActor
extension ScarecrowiOSTests {
    func testLocalLibraryCommitSurvivesOutboxStartFailure() async throws {
        let directory = try makeRecoveryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionID = "00000000-0000-4000-8000-000000000201"
        let audioURL = directory.appendingPathComponent("source.wav")
        try Data(repeating: 7, count: 128).write(to: audioURL, options: .atomic)
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: directory.appendingPathComponent("RecordingLibrary", isDirectory: true))
        let uploader = LiveScarecrowiOSUploader(
            recordingLibrary: library,
            startRecordingLibrary: { try await library.start() },
            startOutbox: { throw ScarecrowOutboxError.storage("outbox unavailable") })

        do {
            try await uploader.prepare()
            XCTFail("delivery preparation must surface the outbox failure")
        } catch {
            XCTAssertEqual(error as? ScarecrowOutboxError, .storage("outbox unavailable"))
        }

        try await uploader.commitRecordingToLibrary(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 1),
            audioURL: audioURL,
            displayTitle: "Offline recording",
            details: nil,
            isIncomplete: false)

        let records = await library.allRecords()
        XCTAssertEqual(records.map(\.sessionID), [sessionID])
    }

    func testLocalLibraryCommitIsBlockedWhenLibraryStartFails() async throws {
        let directory = try makeRecoveryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionID = "00000000-0000-4000-8000-000000000202"
        let audioURL = directory.appendingPathComponent("source.wav")
        try Data(repeating: 7, count: 128).write(to: audioURL, options: .atomic)
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: directory.appendingPathComponent("RecordingLibrary", isDirectory: true))
        let uploader = LiveScarecrowiOSUploader(
            recordingLibrary: library,
            startRecordingLibrary: { throw ScarecrowRecordingLibraryError.storage("library unavailable") },
            startOutbox: {})

        do {
            try await uploader.commitRecordingToLibrary(
                sessionID: sessionID,
                createdAt: Date(timeIntervalSince1970: 1),
                audioURL: audioURL,
                displayTitle: nil,
                details: nil,
                isIncomplete: false)
            XCTFail("local commits must not continue after library startup fails")
        } catch {
            XCTAssertEqual(error as? ScarecrowRecordingLibraryError, .storage("library unavailable"))
        }

        let remainingRecords = await library.allRecords()
        XCTAssertTrue(remainingRecords.isEmpty)
    }

    func testRecordingCatalogLoadsNewestFirstAndRefreshesCurrentState() async {
        let uploader = Uploader(.succeed)
        let older = ScarecrowOutboxRecord(
            sessionID: "00000000-0000-4000-8000-000000000010",
            createdAt: Date(timeIntervalSince1970: 10),
            audioByteCount: 400,
            audioSHA256: String(repeating: "a", count: 64),
            state: .queued)
        let newer = ScarecrowOutboxRecord(
            sessionID: "00000000-0000-4000-8000-000000000011",
            createdAt: Date(timeIntervalSince1970: 20),
            audioByteCount: 800,
            audioSHA256: String(repeating: "b", count: 64),
            state: .acknowledged)
        uploader.packages = [older, newer]
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }

        await model.refreshRecordings()
        XCTAssertEqual(model.recordings.map(\.sessionID), [newer.sessionID, older.sessionID])
        XCTAssertEqual(model.recordings.first?.deliveryStatus, "Delivered to Mac")
        XCTAssertEqual(model.recordings.last?.deliveryStatus, "Waiting to send")

        var failed = older
        failed.state = .failed
        failed.lastError = "Offline"
        uploader.packages = [failed]
        await model.refreshRecordings()
        XCTAssertEqual(model.recordings.map(\.state), [.failed])
        XCTAssertEqual(model.recordings.first?.lastError, "Offline")
    }

    func testRetryUsesPersistedFailedCatalogRowAfterRelaunch() async {
        let uploader = Uploader(.succeed)
        let failed = ScarecrowOutboxRecord(
            sessionID: "00000000-0000-4000-8000-000000000012",
            createdAt: Date(timeIntervalSince1970: 30),
            audioByteCount: 800,
            audioSHA256: String(repeating: "b", count: 64),
            state: .failed,
            lastError: "Offline")
        uploader.packages = [failed]
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }

        await model.refreshRecordings()
        await model.retryUpload()

        XCTAssertEqual(uploader.persistedRetrySessionIDs, [failed.sessionID])
        XCTAssertEqual(model.deliveryState, .success(sessionID: failed.sessionID))
    }

    func testRecordingCatalogFailureIsUnavailableRatherThanEmpty() async {
        let uploader = Uploader(.succeed)
        uploader.catalogFailure = ScarecrowOutboxError.storage("journal unreadable")
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }

        await model.refreshRecordings()
        XCTAssertEqual(
            model.recordingCatalogState,
            .unavailable("Recordings could not be loaded. Try again."))
        XCTAssertTrue(model.recordings.isEmpty)

        uploader.catalogFailure = nil
        await model.refreshRecordings()
        XCTAssertEqual(model.recordingCatalogState, .available)
        XCTAssertTrue(model.recordings.isEmpty)
    }

    func testCompactAnnotationActionsExposeEveryFocusedEditor() {
        XCTAssertEqual(ScarecrowAnnotationAction.allCases.map(\.title), ["Speaker", "Context", "Task", "Note"])
        XCTAssertEqual(
            ScarecrowAnnotationAction.allCases.map(\.accessibilityIdentifier),
            [
                "scarecrow.annotationAction.speaker",
                "scarecrow.annotationAction.context",
                "scarecrow.annotationAction.task",
                "scarecrow.annotationAction.note",
            ])
        XCTAssertTrue(ScarecrowAnnotationAction.allCases.allSatisfy { !$0.symbolName.isEmpty })
    }
}
