import CryptoKit
import Foundation
@testable @_spi(Testing) import ScarecrowShared
import XCTest
@_spi(Testing) import ScarecrowiOS

@MainActor
extension ScarecrowiOSTests {
    func testLaunchRecoveryFinalizesAndEnrollsCaptureInRecordingLibrary() async throws {
        let directory = try makeRecoveryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionID = UUID().uuidString.lowercased()
        let captureURL = try makeIncompleteCapture(in: directory, sessionID: sessionID)
        let uploader = RecordingLibraryUploader(
            libraryDirectory: directory.appendingPathComponent("RecordingLibrary", isDirectory: true))
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: RecorderFactory(),
            uploader: uploader,
            fileDirectory: directory)

        model.discoverIncompleteCaptureAtLaunch()
        XCTAssertEqual(model.incompleteCaptureForRecovery, captureURL)

        await model.recoverIncompleteCapture(.finalize)

        let libraryRecords = try await uploader.recordingLibraryRecords()
        let records = try XCTUnwrap(libraryRecords)
        XCTAssertEqual(records.map(\.sessionID), [sessionID])
        XCTAssertEqual(model.recordings.map(\.sessionID), [sessionID])
        XCTAssertFalse(FileManager.default.fileExists(atPath: captureURL.appendingPathExtension("incomplete").path))
    }

    func testLaunchRecoveryRejectsEmptyCaptureAndRetainsEvidence() async throws {
        let directory = try makeRecoveryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionID = UUID().uuidString.lowercased()
        let captureURL = directory.appendingPathComponent("scarecrow-\(sessionID).wav")
        let marker = captureURL.appendingPathExtension("incomplete")
        try Data(repeating: 0, count: 44).write(to: captureURL, options: .atomic)
        try Data("capture in progress\n".utf8).write(to: marker, options: .atomic)
        let uploader = RecordingLibraryUploader(
            libraryDirectory: directory.appendingPathComponent("RecordingLibrary", isDirectory: true))
        let model = ScarecrowiOSViewModel(
            account: Account(.available), microphone: Microphone(.authorized),
            recorderFactory: RecorderFactory(), uploader: uploader, fileDirectory: directory)

        await model.refreshPreflight()
        model.discoverIncompleteCaptureAtLaunch()
        await model.recoverIncompleteCapture(.finalize)

        let records = try await uploader.recordingLibraryRecords()
        XCTAssertEqual(records, [])
        XCTAssertEqual(model.incompleteCaptureForRecovery, captureURL)
        XCTAssertTrue(FileManager.default.fileExists(atPath: marker.path))
        XCTAssertFalse(model.isReadyToRecord)
        XCTAssertTrue(model.errorMessage?.contains("no audio") == true)
        XCTAssertTrue(model.errorMessage?.contains("Resume") == true)
        XCTAssertTrue(model.errorMessage?.contains("Discard") == true)
        XCTAssertEqual(try Data(contentsOf: captureURL), Data(repeating: 0, count: 44))

        await model.recoverIncompleteCapture(.discard)
        XCTAssertTrue(model.isReadyToRecord)
        XCTAssertNil(model.incompleteCaptureForRecovery)
        XCTAssertFalse(FileManager.default.fileExists(atPath: captureURL.path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: marker.path))
    }

    func testLaunchRecoveryDiscardDoesNotEnrollCaptureInRecordingLibrary() async throws {
        let directory = try makeRecoveryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionID = UUID().uuidString.lowercased()
        let captureURL = try makeIncompleteCapture(in: directory, sessionID: sessionID)
        let uploader = RecordingLibraryUploader(
            libraryDirectory: directory.appendingPathComponent("RecordingLibrary", isDirectory: true))
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: RecorderFactory(),
            uploader: uploader,
            fileDirectory: directory)

        model.discoverIncompleteCaptureAtLaunch()
        XCTAssertTrue(model.hasIncompleteCaptureForRecovery)

        await model.recoverIncompleteCapture(.discard)

        let libraryRecords = try await uploader.recordingLibraryRecords()
        let records = try XCTUnwrap(libraryRecords)
        XCTAssertTrue(records.isEmpty)
        XCTAssertTrue(model.recordings.isEmpty)
        XCTAssertFalse(FileManager.default.fileExists(atPath: captureURL.path))
    }

    func testLaunchRecoveryResumeStopsIntoOneValidatedLibraryRecordAtCurrentClock() async throws {
        let directory = try makeRecoveryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionID = UUID().uuidString.lowercased()
        let captureURL = try makeIncompleteCapture(in: directory, sessionID: sessionID)
        let uploader = RecordingLibraryUploader(
            libraryDirectory: directory.appendingPathComponent("RecordingLibrary", isDirectory: true))
        let recoveredRecorder = RecoveredRecorder(url: captureURL)
        var now = Date(timeIntervalSince1970: 10_000)
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: RecorderFactory(),
            uploader: uploader,
            fileDirectory: directory,
            dateProvider: { now },
            recoveredRecorderProvider: { _ in recoveredRecorder })

        model.discoverIncompleteCaptureAtLaunch()
        await model.recoverIncompleteCapture(.resume)
        XCTAssertEqual(model.elapsedSeconds, 0, accuracy: 0.001)
        let uncommittedRecords = try await uploader.recordingLibraryRecords() ?? []
        XCTAssertTrue(uncommittedRecords.isEmpty)

        now = now.addingTimeInterval(3.25)
        try await Task.sleep(for: .milliseconds(250))
        XCTAssertEqual(model.elapsedSeconds, 3.25, accuracy: 0.001)
        await model.stopRecordingAndUpload()

        let libraryRecords = try await uploader.recordingLibraryRecords()
        let records = try XCTUnwrap(libraryRecords)
        XCTAssertEqual(records.map(\.sessionID), [sessionID])
        let validatedAssetURL = try await uploader.recordingAssetURL(sessionID: sessionID)
        XCTAssertTrue(FileManager.default.fileExists(atPath: validatedAssetURL.path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: captureURL.appendingPathExtension("incomplete").path))
    }

    func makeRecoveryDirectory() throws -> URL {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-recovery-tests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        return directory
    }

    private func makeIncompleteCapture(in directory: URL, sessionID: String) throws -> URL {
        let captureURL = directory.appendingPathComponent("scarecrow-\(sessionID).wav")
        // The success fixture includes two synthetic Int16 PCM samples after
        // the unfinished header; a header alone is not recoverable audio.
        var bytes = Data(repeating: 0, count: 44)
        bytes.append(contentsOf: [1, 0, 255, 255])
        try bytes.write(to: captureURL, options: .atomic)
        try Data("capture in progress\n".utf8).write(
            to: captureURL.appendingPathExtension("incomplete"),
            options: .atomic)
        return captureURL
    }
}
