import AVFoundation
import Foundation
@testable @_spi(Testing) import ScarecrowShared
@testable @_spi(Testing) import ScarecrowiOS
import XCTest

@MainActor
final class ScarecrowCaptureEnrollmentRetryTests: XCTestCase {
    private enum Failure: Error { case firstCommit }

    private final class FixedAnalyzer: ScarecrowClosedAudioAnalyzing {
        let transcript: ScarecrowSpeechTranscript

        init(_ transcript: ScarecrowSpeechTranscript) { self.transcript = transcript }

        func analyze(
            _ file: AVAudioFile,
            onFinalTranscript: @escaping @MainActor (ScarecrowSpeechTranscript) throws -> Void
        ) async throws -> Double {
            try onFinalTranscript(transcript)
            return 2.9999375
        }
    }

    private final class FailOnceUploader: ScarecrowiOSUploadProviding {
        private(set) var commitCount = 0
        private(set) var committedEvents: [ScarecrowEventsAsset] = []

        func commitRecordingToLibrary(
            sessionID: String,
            createdAt: Date,
            audioURL: URL,
            displayTitle: String?,
            details: String?,
            isIncomplete: Bool,
            eventsAsset: ScarecrowEventsAsset?
        ) async throws {
            commitCount += 1
            if commitCount == 1 { throw Failure.firstCommit }
            if let eventsAsset { committedEvents.append(eventsAsset) }
        }

        func upload(
            sessionID: String,
            createdAt: Date,
            audioURL: URL,
            manifestURL: URL,
            byteCount: Int64,
            audioSHA256: String,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
        ) async throws -> ScarecrowUploadResult {
            throw Failure.firstCommit
        }
    }

    func testCommittedReplaySurvivesFailedEnrollmentAndRetriesWithoutSpeech() async throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("capture-enrollment-retry-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let sessionID = "00000000-0000-4000-8000-000000000301"
        let audioURL = root.appendingPathComponent("scarecrow-\(sessionID).wav")
        try writeWAV(to: audioURL)
        let originalAudio = try Data(contentsOf: audioURL)
        let createdAt = Date(timeIntervalSince1970: 100)
        let transcript = ScarecrowSpeechTranscript(
            text: "words recovered after restart", startSeconds: 1, endSeconds: 2, isFinal: true)
        let journal = ScarecrowCaptureJournal(audioURL: audioURL, sessionID: sessionID, createdAt: createdAt)
        try journal.persist()
        try journal.recordAudioClosed(frameCount: 48_000, uncovered: [
            .init(startSeconds: 0, endSeconds: 3),
        ])
        let generation = try await ScarecrowTranscriptCatchUp(analyzer: FixedAnalyzer(transcript))
            .transcribeClosedCapture(audioURL: audioURL, expectedSampleFrameCount: 48_000).generation
        try journal.applyCatchUp(generation: generation, isLegacy: false)
        let replayURL = try XCTUnwrap(journal.state.replayTranscriptURL)

        let enrollment = ScarecrowCaptureEnrollment(directory: root)
        let closing = ScarecrowCaptureEnrollmentIntent(
            sessionID: sessionID, createdAt: createdAt, audioURL: audioURL, stage: .closing,
            eventsAsset: .init(events: [.lifecycle(event: "recording_started", timestamp: createdAt)]),
            displayTitle: nil, details: nil, audioProvenClosed: false,
            speechFinalized: false, speechFailure: nil)
        try enrollment.persist(closing)
        _ = try enrollment.finalize(
            closing,
            outcome: .init(
                microphone: .stopped, audio: .durablyClosed,
                speech: .incomplete(reason: "Speech was not available at Stop."),
                audioCoverage: .analyzerUnavailable(capturedAudioRange: .init(startSeconds: 0, endSeconds: 3)),
                capturedSampleFrameCount: 48_000),
            eventsAsset: closing.eventsAsset)

        var analyzerFactoryCalls = 0
        let uploader = FailOnceUploader()
        let model = ScarecrowiOSViewModel(
            account: ScarecrowiOSTests.Account(.available),
            microphone: ScarecrowiOSTests.Microphone(.authorized),
            recorderFactory: ScarecrowiOSTests.RecorderFactory(),
            uploader: uploader,
            fileDirectory: root,
            transcriptCatchUpFactory: {
                analyzerFactoryCalls += 1
                return ScarecrowTranscriptCatchUp(analyzer: FailingClosedAudioAnalyzer())
            })

        try model.enrollment.restore()
        await model.retryPendingSaves()
        XCTAssertEqual(uploader.commitCount, 1)
        XCTAssertEqual(analyzerFactoryCalls, 0)
        XCTAssertEqual(model.pendingSaveCount, 1)
        XCTAssertTrue(FileManager.default.fileExists(atPath: ScarecrowCaptureJournal.journalURL(for: audioURL).path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: replayURL.path))
        XCTAssertEqual(try Data(contentsOf: audioURL), originalAudio)

        await model.retryPendingSaves()

        XCTAssertEqual(uploader.commitCount, 2)
        XCTAssertEqual(analyzerFactoryCalls, 0)
        XCTAssertEqual(model.pendingSaveCount, 0)
        XCTAssertTrue(uploader.committedEvents[0].events.contains { $0.text == transcript.text })
        XCTAssertFalse(FileManager.default.fileExists(atPath: ScarecrowCaptureJournal.journalURL(for: audioURL).path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: replayURL.path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: audioURL.appendingPathExtension("enrollment").path))
        XCTAssertEqual(try Data(contentsOf: audioURL), originalAudio)
    }

    private func writeWAV(to url: URL) throws {
        let writer = ScarecrowWAVWriter(url: url)
        try writer.open()
        let silence = [Int16](repeating: 0, count: 2_048)
        var remaining = 48_000
        while remaining > 0 {
            let count = min(remaining, silence.count)
            try silence.withUnsafeBufferPointer { buffer in
                try writer.append(UnsafeBufferPointer(start: buffer.baseAddress, count: count))
            }
            remaining -= count
        }
        try writer.closeDurably()
    }
}
