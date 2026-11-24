import AVFoundation
import CryptoKit
import Foundation
import ScarecrowShared
@testable import ScarecrowiOS
import XCTest

@MainActor
final class ScarecrowCaptureJournalTests: XCTestCase {
    private enum TestError: Error { case forcedFailure }

    private final class AnalyzerCallCount { var value = 0 }

    private final class JournalFailureInjector: @unchecked Sendable {
        private let lock = NSLock()
        private var remainingFailures = 1
        private var failuresObserved = 0

        func didPersist(_ url: URL) throws {
            guard url.pathExtension == "journal",
                  let data = try? Data(contentsOf: url),
                  String(decoding: data, as: UTF8.self).contains("Scarecrow task follow up") else { return }
            lock.lock()
            let shouldFail = remainingFailures > 0
            if shouldFail {
                remainingFailures -= 1
                failuresObserved += 1
            }
            lock.unlock()
            if shouldFail { throw CocoaError(.fileWriteUnknown) }
        }

        func failureCount() -> Int {
            lock.lock()
            defer { lock.unlock() }
            return failuresObserved
        }
    }

    private final class FinalTranscriptRecorder: ScarecrowiOSAudioRecording {
        private(set) var isRecording = false
        private let url: URL
        private let transcript: ScarecrowSpeechTranscript

        init(url: URL, transcript: ScarecrowSpeechTranscript) {
            self.url = url
            self.transcript = transcript
        }

        func start() throws { isRecording = true }
        func stop() { isRecording = false }

        func close() async -> ScarecrowSpeechCloseOutcome {
            isRecording = false
            do {
                try writeAudio()
                let range = ScarecrowSpeechAudioRange(startSeconds: 0, endSeconds: 3)
                return .init(
                    microphone: .stopped, audio: .durablyClosed, speech: .finalized,
                    transcripts: [transcript],
                    audioCoverage: .init(coveredAudioRange: range, uncoveredAudioRange: nil),
                    capturedSampleFrameCount: 48_000)
            } catch {
                return .init(
                    microphone: .stopped, audio: .failed(reason: error.localizedDescription),
                    speech: .incomplete(reason: error.localizedDescription))
            }
        }

        private func writeAudio() throws {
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

    private final class FinalTranscriptRecorderFactory: ScarecrowiOSAudioRecorderProviding {
        let transcript: ScarecrowSpeechTranscript

        init(transcript: ScarecrowSpeechTranscript) { self.transcript = transcript }

        func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
            FinalTranscriptRecorder(url: url, transcript: transcript)
        }
    }

    private final class FixedAnalyzer: ScarecrowClosedAudioAnalyzing {
        let transcripts: [ScarecrowSpeechTranscript]
        let finalSampleTime: Double
        let shouldFail: Bool

        init(_ transcripts: [ScarecrowSpeechTranscript], finalSampleTime: Double, shouldFail: Bool = false) {
            self.transcripts = transcripts
            self.finalSampleTime = finalSampleTime
            self.shouldFail = shouldFail
        }

        func analyze(
            _ file: AVAudioFile,
            onFinalTranscript: @escaping @MainActor (ScarecrowSpeechTranscript) throws -> Void
        ) async throws -> Double {
            for transcript in transcripts { try onFinalTranscript(transcript) }
            if shouldFail { throw TestError.forcedFailure }
            return finalSampleTime
        }
    }

    func testCatchUpRetryReplacesDerivedCommandsWithoutLosingManualEvents() async throws {
        let audioURL = try makeWAV(seconds: 6)
        defer { try? FileManager.default.removeItem(at: audioURL.deletingLastPathComponent()) }
        let journal = ScarecrowCaptureJournal(
            audioURL: audioURL,
            sessionID: sessionID(from: audioURL),
            createdAt: Date(timeIntervalSince1970: 100))
        try journal.persist()
        try journal.recordAudioClosed(frameCount: 96_000, uncovered: [
            .init(startSeconds: 0, endSeconds: 6),
        ])
        try journal.recordManualChange(
            action: .context, value: "Call with design", audioFrame: 0,
            timestamp: Date(timeIntervalSince1970: 100))

        let first = try await makeGeneration(audioURL, transcripts: [
            command("Scarecrow task send report", from: 1, to: 2),
            command("Scarecrow task send report", from: 4, to: 5),
        ])
        try journal.applyCatchUp(generation: first, isLegacy: false)
        let firstEffectIDs = journal.state.executedCommands
            .filter { $0.isCatchUp == true }.map(\.replayID)
        let firstCommandEventIDs = catchUpCommandEvents(in: journal.state.events).map(\.id)

        let retry = try await makeGeneration(audioURL, transcripts: [
            command("Scarecrow task send report", from: 1.01, to: 2.01),
            command("Scarecrow task send report", from: 4.01, to: 5.01),
        ])
        try journal.applyCatchUp(generation: retry, isLegacy: false)

        XCTAssertEqual(journal.state.acceptedAnnotationValues[ScarecrowAnnotationAction.task.rawValue],
                       "send report\nsend report")
        XCTAssertEqual(journal.state.executedCommands.filter { $0.isCatchUp == true }.count, 2)
        XCTAssertEqual(journal.state.executedCommands.filter { $0.isCatchUp == true }.map(\.replayID), firstEffectIDs)
        XCTAssertEqual(catchUpCommandEvents(in: journal.state.events).count, 2)
        XCTAssertEqual(catchUpCommandEvents(in: journal.state.events).map(\.id), firstCommandEventIDs)
        XCTAssertTrue(journal.state.events.contains { $0.text == "Call with design" })
        XCTAssertFalse(FileManager.default.fileExists(atPath: first.transcriptURL.path))

        var sidecarTranscripts: [ScarecrowSessionEvent] = []
        try journal.appendCatchUpTranscriptEvents(into: &sidecarTranscripts)
        XCTAssertEqual(sidecarTranscripts.count, 2)
        XCTAssertEqual(sidecarTranscripts.map { $0.metadata?[ScarecrowEventMetadataKey.rangeStartMilliseconds] },
                       ["1010", "4010"])
    }

    func testLaterManualValueWinsWhileLaterSpokenCommandStillApplies() async throws {
        let audioURL = try makeWAV(seconds: 6)
        defer { try? FileManager.default.removeItem(at: audioURL.deletingLastPathComponent()) }
        let journal = ScarecrowCaptureJournal(
            audioURL: audioURL,
            sessionID: sessionID(from: audioURL),
            createdAt: Date(timeIntervalSince1970: 100))
        try journal.persist()
        try journal.recordAudioClosed(frameCount: 96_000, uncovered: [
            .init(startSeconds: 0, endSeconds: 6),
        ])
        let liveCommand = try XCTUnwrap(ScarecrowSpokenAnnotationCommand.parse("Scarecrow task old task"))
        XCTAssertTrue(try journal.recordSpokenCommand(
            command: liveCommand, replayID: "live-1", startFrame: 16_000, endFrame: 32_000,
            timestamp: Date(timeIntervalSince1970: 101)))
        try journal.recordManualChange(
            action: .task, value: "Manual replacement", audioFrame: 48_000,
            timestamp: Date(timeIntervalSince1970: 103))

        let generation = try await makeGeneration(audioURL, transcripts: [
            command("Scarecrow task old task", from: 1.01, to: 2.01),
            command("Scarecrow task new task", from: 4, to: 5),
        ])
        try journal.applyCatchUp(generation: generation, isLegacy: false)

        XCTAssertEqual(journal.state.acceptedAnnotationValues[ScarecrowAnnotationAction.task.rawValue],
                       "Manual replacement\nnew task")
        XCTAssertEqual(journal.state.executedCommands.count, 2)
        XCTAssertEqual(catchUpCommandEvents(in: journal.state.events).count, 1)
        XCTAssertTrue(journal.state.events.contains { $0.text == "Manual replacement" })
    }

    func testFailedPartialReplayKeepsPriorGenerationAndRestoreRemovesOrphans() async throws {
        let audioURL = try makeWAV(seconds: 3)
        defer { try? FileManager.default.removeItem(at: audioURL.deletingLastPathComponent()) }
        let journal = ScarecrowCaptureJournal(
            audioURL: audioURL,
            sessionID: sessionID(from: audioURL),
            createdAt: Date(timeIntervalSince1970: 100))
        try journal.persist()
        try journal.recordAudioClosed(frameCount: 48_000, uncovered: [
            .init(startSeconds: 0, endSeconds: 3),
        ])
        let valid = try await makeGeneration(audioURL, transcripts: [command("hello there", from: 1, to: 2)])
        try journal.applyCatchUp(generation: valid, isLegacy: false)
        let committedState = journal.state

        let damaged = try await makeGeneration(audioURL, transcripts: [command("new phrase", from: 1, to: 2)])
        var bytes = try Data(contentsOf: damaged.transcriptURL)
        bytes.append(0x20)
        try bytes.write(to: damaged.transcriptURL)
        XCTAssertThrowsError(try journal.applyCatchUp(generation: damaged, isLegacy: false))
        XCTAssertEqual(journal.state, committedState)

        let restored = ScarecrowCaptureJournal(
            audioURL: audioURL,
            sessionID: sessionID(from: audioURL),
            createdAt: Date(timeIntervalSince1970: 100))
        try restored.restore()
        XCTAssertEqual(restored.state.replayTranscriptURL, valid.transcriptURL)
        XCTAssertTrue(FileManager.default.fileExists(atPath: valid.transcriptURL.path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: damaged.transcriptURL.path))
    }

    func testCatchUpStageCannotBeAttachedToAnotherSessionWithSameFrameCount() async throws {
        let firstURL = try makeWAV(seconds: 2)
        let root = firstURL.deletingLastPathComponent()
        let secondID = "00000000-0000-4000-8000-000000000202"
        let secondURL = root.appendingPathComponent("scarecrow-\(secondID).wav")
        try FileManager.default.copyItem(at: firstURL, to: secondURL)
        defer { try? FileManager.default.removeItem(at: root) }
        let journal = ScarecrowCaptureJournal(
            audioURL: firstURL, sessionID: sessionID(from: firstURL), createdAt: Date(timeIntervalSince1970: 100))
        try journal.persist()
        try journal.recordAudioClosed(frameCount: 32_000, uncovered: [
            .init(startSeconds: 0, endSeconds: 2),
        ])
        let generation = try await makeGeneration(secondURL, transcripts: [command("foreign result", from: 1, to: 1.5)])

        XCTAssertThrowsError(try journal.applyCatchUp(generation: generation, isLegacy: false))
        XCTAssertNil(journal.state.replayTranscriptURL)
    }

    func testManualJournalWriteFailureDoesNotAdvanceAcceptedState() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("capture-journal-failure-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let blockingFile = root.appendingPathComponent("occupied")
        try Data([1]).write(to: blockingFile)
        let audioURL = blockingFile.appendingPathComponent("capture.wav")
        let journal = ScarecrowCaptureJournal(
            audioURL: audioURL, sessionID: "disk-failure", createdAt: Date(timeIntervalSince1970: 100))

        XCTAssertThrowsError(try journal.recordManualChange(
            action: .note, value: "Retain this draft", audioFrame: 0,
            timestamp: Date(timeIntervalSince1970: 100)))
        XCTAssertNil(journal.state.acceptedAnnotationValues[ScarecrowAnnotationAction.note.rawValue])
        XCTAssertTrue(journal.state.events.isEmpty)
    }

    func testPendingCaptureRetryKeepsAudioAndSameIDAfterPartialFailure() async throws {
        let audioURL = try makeWAV(seconds: 3)
        let root = audioURL.deletingLastPathComponent()
        defer { try? FileManager.default.removeItem(at: root) }
        let originalAudio = try Data(contentsOf: audioURL)
        let sessionID = sessionID(from: audioURL)
        let createdAt = Date(timeIntervalSince1970: 100)
        let uploader = ScarecrowiOSTests.Uploader(.succeed)
        let calls = AnalyzerCallCount()
        let transcript = command("words after interruption", from: 1, to: 2)
        let model = makeModel(
            directory: root,
            uploader: uploader,
            transcriptCatchUpFactory: {
                calls.value += 1
                return ScarecrowTranscriptCatchUp(analyzer: FixedAnalyzer(
                    [transcript], finalSampleTime: 2.9999375, shouldFail: calls.value == 1))
            })
        let pending = try makePendingIntent(audioURL: audioURL, sessionID: sessionID,
                                            createdAt: createdAt, enrollment: model.enrollment)

        await model.retryPendingSaves()
        XCTAssertEqual(calls.value, 1)
        XCTAssertEqual(model.pendingSaveCount, 1)
        XCTAssertTrue(model.pendingSaveError?.contains("Transcript recovery did not finish") == true)
        XCTAssertEqual(try Data(contentsOf: audioURL), originalAudio)
        XCTAssertTrue(FileManager.default.fileExists(atPath: audioURL.appendingPathExtension("enrollment").path))

        await model.retryPendingSaves()

        XCTAssertEqual(calls.value, 2)
        XCTAssertEqual(model.pendingSaveCount, 0)
        XCTAssertEqual(model.enrollment.pendingSaves, [])
        XCTAssertEqual(uploader.committedEvents.count, 1)
        XCTAssertEqual(uploader.committedEvents[0].events.first?.timestamp, createdAt)
        XCTAssertTrue(uploader.committedEvents[0].events.contains { $0.text == transcript.text })
        XCTAssertFalse(FileManager.default.fileExists(atPath: audioURL.appendingPathExtension("enrollment").path))
        XCTAssertEqual(try Data(contentsOf: audioURL), originalAudio)
        XCTAssertEqual(pending.sessionID, sessionID)
    }

    func testPendingSaveReusesCommittedReplayWhenSpeechBecomesUnavailable() async throws {
        let audioURL = try makeWAV(seconds: 3)
        let root = audioURL.deletingLastPathComponent()
        defer { try? FileManager.default.removeItem(at: root) }
        let sessionID = sessionID(from: audioURL)
        let createdAt = Date(timeIntervalSince1970: 100)
        let journal = ScarecrowCaptureJournal(audioURL: audioURL, sessionID: sessionID, createdAt: createdAt)
        try journal.persist()
        try journal.recordAudioClosed(frameCount: 48_000, uncovered: [
            .init(startSeconds: 0, endSeconds: 3),
        ])
        let transcript = command("already analyzed", from: 1, to: 2)
        let generation = try await makeGeneration(audioURL, transcripts: [transcript])
        try journal.applyCatchUp(generation: generation, isLegacy: false)

        let calls = AnalyzerCallCount()
        let uploader = ScarecrowiOSTests.Uploader(.succeed)
        let model = makeModel(
            directory: root,
            uploader: uploader,
            transcriptCatchUpFactory: {
                calls.value += 1
                return ScarecrowTranscriptCatchUp(analyzer: FixedAnalyzer([], finalSampleTime: 2.9999375, shouldFail: true))
            })
        _ = try makePendingIntent(audioURL: audioURL, sessionID: sessionID,
                                  createdAt: createdAt, enrollment: model.enrollment)

        await model.retryPendingSaves()

        XCTAssertEqual(calls.value, 0, "A committed, verified replay must survive analyzer unavailability.")
        XCTAssertEqual(model.pendingSaveCount, 0)
        XCTAssertTrue(uploader.committedEvents[0].events.contains { $0.text == transcript.text })
        XCTAssertFalse(FileManager.default.fileExists(atPath: generation.transcriptURL.path))
    }

    func testStopRecoversFinalTranscriptAfterJournalPersistenceFailure() async throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("capture-journal-stop-failure-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let transcript = command("Scarecrow task follow up", from: 1, to: 2)
        let injector = JournalFailureInjector()
        let analyzerCalls = AnalyzerCallCount()
        let uploader = ScarecrowiOSTests.Uploader(.succeed)
        let model = makeModel(
            directory: root,
            uploader: uploader,
            recorderFactory: FinalTranscriptRecorderFactory(transcript: transcript),
            captureJournalDurability: ScarecrowRecordingDurability(didPersist: { try injector.didPersist($0) }),
            transcriptCatchUpFactory: {
                analyzerCalls.value += 1
                return ScarecrowTranscriptCatchUp(analyzer: FixedAnalyzer(
                    [transcript], finalSampleTime: 2.9999375))
            })
        await model.refreshPreflight()
        model.startRecording()
        let audioURL = try XCTUnwrap(model.recordingURL)

        await model.stopRecordingAndUpload()
        await model.pendingSaveRecoveryTask?.value

        let asset = try XCTUnwrap(uploader.committedEvents.first)
        XCTAssertEqual(injector.failureCount(), 1)
        XCTAssertEqual(analyzerCalls.value, 1, "A failed final event write must route through closed-WAV recovery.")
        XCTAssertEqual(asset.events.filter { $0.kind == .transcriptSegment && $0.text == transcript.text }.count, 1)
        XCTAssertEqual(asset.events.filter {
            $0.kind == .task && $0.text == "follow up" &&
                $0.metadata?[ScarecrowEventMetadataKey.annotationSourceID]?.hasPrefix("catchup-command-") == true
        }.count, 1)
        XCTAssertNil(model.lastSpokenCommandConfirmation, "The failed journal write must not confirm a command early.")
        XCTAssertTrue(FileManager.default.fileExists(atPath: audioURL.path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: audioURL.appendingPathExtension("enrollment").path))
    }

    private func command(_ text: String, from start: Double, to end: Double) -> ScarecrowSpeechTranscript {
        .init(text: text, startSeconds: start, endSeconds: end, isFinal: true)
    }

    private func makeGeneration(
        _ audioURL: URL,
        transcripts: [ScarecrowSpeechTranscript]
    ) async throws -> ScarecrowTranscriptReplayGeneration {
        let file = try AVAudioFile(forReading: audioURL)
        let finalSampleTime = Double(file.length - 1) / file.fileFormat.sampleRate
        return try await ScarecrowTranscriptCatchUp(
            analyzer: FixedAnalyzer(transcripts, finalSampleTime: finalSampleTime))
            .transcribeClosedCapture(audioURL: audioURL).generation
    }

    private func makeWAV(seconds: Int) throws -> URL {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("capture-journal-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let sessionID = "00000000-0000-4000-8000-000000000201"
        let audioURL = root.appendingPathComponent("scarecrow-\(sessionID).wav")
        let writer = ScarecrowWAVWriter(url: audioURL)
        try writer.open()
        let totalFrames = seconds * 16_000
        let silence = [Int16](repeating: 0, count: 2_048)
        var remaining = totalFrames
        while remaining > 0 {
            let count = min(remaining, silence.count)
            try silence.withUnsafeBufferPointer { buffer in
                try writer.append(UnsafeBufferPointer(start: buffer.baseAddress, count: count))
            }
            remaining -= count
        }
        try writer.closeDurably()
        return audioURL
    }

    private func sessionID(from url: URL) -> String {
        url.deletingPathExtension().lastPathComponent.replacingOccurrences(of: "scarecrow-", with: "")
    }

    private func catchUpCommandEvents(in events: [ScarecrowSessionEvent]) -> [ScarecrowSessionEvent] {
        events.filter {
            $0.metadata?[ScarecrowEventMetadataKey.annotationSourceID]?.hasPrefix("catchup-command-") == true
        }
    }

    private func makePendingIntent(
        audioURL: URL,
        sessionID: String,
        createdAt: Date,
        enrollment: ScarecrowCaptureEnrollment
    ) throws -> ScarecrowCaptureEnrollmentIntent {
        let events = ScarecrowEventsAsset(events: [
            .lifecycle(event: "recording_started", timestamp: createdAt, id: "start-\(sessionID)"),
            .note(text: "Original note", timestamp: createdAt, id: "note-\(sessionID)"),
            .lifecycle(event: "recording_stopped", timestamp: createdAt.addingTimeInterval(3), id: "stop-\(sessionID)"),
        ])
        let closing = ScarecrowCaptureEnrollmentIntent(
            sessionID: sessionID,
            createdAt: createdAt,
            audioURL: audioURL,
            stage: .closing,
            eventsAsset: events,
            displayTitle: nil,
            details: nil,
            audioProvenClosed: false,
            speechFinalized: false,
            speechFailure: nil)
        try enrollment.persist(closing)
        let covered = ScarecrowSpeechAudioRange(startSeconds: 0, endSeconds: 3)
        let close = ScarecrowSpeechCloseOutcome(
            microphone: .stopped,
            audio: .durablyClosed,
            speech: .incomplete(reason: "Speech did not finish."),
            audioCoverage: .analyzerUnavailable(capturedAudioRange: covered),
            capturedSampleFrameCount: 48_000)
        return try enrollment.finalize(closing, outcome: close, eventsAsset: events)
    }

    private func makeModel(
        directory: URL,
        uploader: ScarecrowiOSTests.Uploader,
        recorderFactory: (any ScarecrowiOSAudioRecorderProviding)? = nil,
        captureJournalDurability: ScarecrowRecordingDurability = .init(),
        transcriptCatchUpFactory: @escaping @MainActor () -> ScarecrowTranscriptCatchUp
    ) -> ScarecrowiOSViewModel {
        ScarecrowiOSViewModel(
            account: ScarecrowiOSTests.Account(.available),
            microphone: ScarecrowiOSTests.Microphone(.authorized),
            recorderFactory: recorderFactory ?? ScarecrowiOSTests.RecorderFactory(),
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: { "unused-test-session" },
            dateProvider: { Date(timeIntervalSince1970: 200) },
            captureJournalDurability: captureJournalDurability,
            transcriptCatchUpFactory: transcriptCatchUpFactory)
    }
}
