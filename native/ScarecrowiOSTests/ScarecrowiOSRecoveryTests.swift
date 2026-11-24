import AVFoundation
import CryptoKit
import Foundation
@testable @_spi(Testing) import ScarecrowShared
import XCTest
@testable @_spi(Testing) import ScarecrowiOS

@MainActor
extension ScarecrowiOSTests {
    func testLaunchRecoveryKeepsOfflineAudioPendingThenEnrollsAfterCatchUp() async throws {
        let directory = try makeRecoveryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionID = UUID().uuidString.lowercased()
        let captureURL = try makeIncompleteCapture(
            in: directory, sessionID: sessionID, sampleFrameCount: 16_000)
        let libraryDirectory = directory.appendingPathComponent("RecordingLibrary", isDirectory: true)
        let firstUploader = RecordingLibraryUploader(libraryDirectory: libraryDirectory)
        let offlineModel = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: RecorderFactory(),
            uploader: firstUploader,
            fileDirectory: directory,
            transcriptCatchUpFactory: {
                ScarecrowTranscriptCatchUp(analyzer: FailingClosedAudioAnalyzer())
            })

        offlineModel.discoverIncompleteCaptureAtLaunch()
        XCTAssertEqual(offlineModel.incompleteCaptureForRecovery, captureURL)

        await offlineModel.recoverIncompleteCapture(.finalize)

        let offlineRows = try await firstUploader.recordingLibraryRecords() ?? []
        XCTAssertTrue(offlineRows.isEmpty, "Unverified speech must remain pending instead of being enrolled as complete.")
        XCTAssertEqual(offlineModel.pendingSaveCount, 1)
        XCTAssertTrue(offlineModel.pendingSaveError?.contains("Audio is saved on this iPhone") == true)
        XCTAssertTrue(offlineModel.pendingSaveError?.contains("Tap Retry") == true)
        XCTAssertEqual(offlineModel.enrollment.pendingSaves.map(\.sessionID), [sessionID])
        XCTAssertTrue(FileManager.default.fileExists(atPath: captureURL.path))
        let marker = captureURL.appendingPathExtension("incomplete")
        XCTAssertTrue(FileManager.default.fileExists(atPath: marker.path))
        XCTAssertEqual(try AVAudioFile(forReading: captureURL).length, 16_000)
        let preservedAudio = try Data(contentsOf: captureURL)

        // A fresh model restores the durable same-ID enrollment and succeeds
        // only after an injected analyzer verifies complete WAV coverage.
        let retryUploader = RecordingLibraryUploader(libraryDirectory: libraryDirectory)
        let retryModel = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: RecorderFactory(),
            uploader: retryUploader,
            fileDirectory: directory,
            transcriptCatchUpFactory: {
                ScarecrowTranscriptCatchUp(analyzer: SuccessfulRecoveryAnalyzer())
            })
        retryModel.discoverIncompleteCaptureAtLaunch()
        XCTAssertNil(retryModel.incompleteCaptureForRecovery)
        XCTAssertEqual(retryModel.pendingSaveCount, 1)
        await retryModel.refreshPreflight()
        let recoveryTask = retryModel.pendingSaveRecoveryTask
        await recoveryTask?.value

        let records = try await retryUploader.recordingLibraryRecords() ?? []
        XCTAssertEqual(records.map(\.sessionID), [sessionID])
        XCTAssertFalse(try XCTUnwrap(records.first).isIncomplete)
        XCTAssertEqual(retryModel.recordings.map(\.sessionID), [sessionID])
        XCTAssertEqual(retryModel.pendingSaveCount, 0)
        XCTAssertNil(retryModel.pendingSaveError)
        XCTAssertFalse(FileManager.default.fileExists(atPath: marker.path))

        let record = try XCTUnwrap(records.first)
        let eventsURL = libraryDirectory.appendingPathComponent("Assets", isDirectory: true)
            .appendingPathComponent(sessionID, isDirectory: true)
            .appendingPathComponent(try XCTUnwrap(record.eventsFileName))
        let events = try ScarecrowEventsAsset.decodeCanonicalJSONL(Data(contentsOf: eventsURL)).events
        let recoveredTranscript = try XCTUnwrap(events.first { $0.kind == .transcriptSegment })
        XCTAssertEqual(recoveredTranscript.text, "recovered phrase")
        XCTAssertEqual(
            recoveredTranscript.metadata?[ScarecrowEventMetadataKey.rangeStartMilliseconds], "250")
        XCTAssertEqual(
            recoveredTranscript.metadata?[ScarecrowEventMetadataKey.rangeEndMilliseconds], "750")

        let libraryAudioURL = try await retryUploader.recordingAssetURL(sessionID: sessionID)
        XCTAssertEqual(try Data(contentsOf: libraryAudioURL), preservedAudio)
        if FileManager.default.fileExists(atPath: captureURL.path) {
            XCTAssertEqual(try Data(contentsOf: captureURL), preservedAudio)
        }
        await retryModel.retryPendingSaves()
        let afterRetryRows = try await retryUploader.recordingLibraryRecords() ?? []
        XCTAssertEqual(afterRetryRows.map(\.sessionID), [sessionID])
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

    private func makeIncompleteCapture(
        in directory: URL,
        sessionID: String,
        sampleFrameCount: Int = 2
    ) throws -> URL {
        let captureURL = directory.appendingPathComponent("scarecrow-\(sessionID).wav")
        // A header alone is not recoverable audio. Allow the success case to
        // carry one second so its persisted event has visible millisecond timing.
        var bytes = Data(repeating: 0, count: 44)
        bytes.append(Data(repeating: 0, count: sampleFrameCount * MemoryLayout<Int16>.size))
        try bytes.write(to: captureURL, options: .atomic)
        try Data("capture in progress\n".utf8).write(
            to: captureURL.appendingPathExtension("incomplete"),
            options: .atomic)
        return captureURL
    }
}

@MainActor
private final class SuccessfulRecoveryAnalyzer: ScarecrowClosedAudioAnalyzing {
    func analyze(
        _ file: AVAudioFile,
        onFinalTranscript: @escaping @MainActor (ScarecrowSpeechTranscript) throws -> Void
    ) async throws -> Double {
        let duration = Double(file.length) / 16_000
        try onFinalTranscript(.init(
            text: "recovered phrase",
            startSeconds: 0.25,
            endSeconds: 0.75,
            isFinal: true))
        return duration
    }
}
