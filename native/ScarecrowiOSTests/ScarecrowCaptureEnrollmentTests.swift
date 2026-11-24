import Foundation
import ScarecrowShared
import SwiftUI
@testable import ScarecrowiOS
import XCTest

private final class PersistenceTrace: @unchecked Sendable {
    private let lock = NSLock()
    private var names: [String] = []
    var failingName: String?
    func persisted(_ url: URL) throws {
        try lock.withLock {
            names.append(url.lastPathComponent)
            if url.lastPathComponent == failingName { throw CocoaError(.fileWriteUnknown) }
        }
    }
    var snapshot: [String] { lock.withLock { names } }
}

@MainActor
final class ScarecrowCaptureEnrollmentTests: XCTestCase {
    private let session = "00000000-0000-4000-8000-000000000101"

    private func directory() throws -> URL {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("capture-enrollment-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        return root
    }

    private func intent(_ root: URL) -> ScarecrowCaptureEnrollmentIntent {
        .init(sessionID: session, createdAt: Date(timeIntervalSince1970: 100),
              audioURL: root.appendingPathComponent("scarecrow-\(session).wav"), stage: .closing,
              eventsAsset: .init(events: [.note(text: "Synthetic note", timestamp: Date(timeIntervalSince1970: 100), id: "stable-note")]),
              displayTitle: "Synthetic recording", details: nil, audioProvenClosed: false,
              speechFinalized: false, speechFailure: nil)
    }

    private func assets(_ intent: ScarecrowCaptureEnrollmentIntent) throws {
        try Data(repeating: 42, count: 128).write(to: intent.audioURL)
        try Data("capture in progress".utf8).write(to: intent.audioURL.appendingPathExtension("incomplete"))
    }

    final class Uploader: @unchecked Sendable, ScarecrowiOSUploadProviding {
        let library: ScarecrowRecordingLibrary?
        var fail = false
        var commits = 0
        var uploads = 0
        var holdCommit = false
        var commitGate: CheckedContinuation<Void, Never>?
        var removeAudioAfterCommit = false
        var committedEvents: [ScarecrowEventsAsset?] = []
        var incomplete: [Bool] = []
        var releaseCaptureStaging = false
        var archiveURL: URL?
        init(library: ScarecrowRecordingLibrary? = nil) { self.library = library }
        var canReleaseCaptureStaging: Bool { releaseCaptureStaging }
        func commitRecordingToLibrary(sessionID: String, createdAt: Date, audioURL: URL,
                                      displayTitle: String?, details: String?, isIncomplete: Bool,
                                      eventsAsset: ScarecrowEventsAsset?) async throws {
            commits += 1
            if holdCommit { await withCheckedContinuation { commitGate = $0 } }
            if fail { throw CocoaError(.fileWriteUnknown) }
            committedEvents.append(eventsAsset)
            incomplete.append(isIncomplete)
            if removeAudioAfterCommit { try FileManager.default.removeItem(at: audioURL) }
            if let library {
                _ = try await library.commitLocalRecording(sessionID: sessionID, createdAt: createdAt,
                    audioSourceURL: audioURL, displayTitle: displayTitle, details: details,
                    isIncomplete: isIncomplete, eventsAsset: eventsAsset)
            }
        }
        func upload(sessionID: String, createdAt: Date, audioURL: URL, manifestURL: URL,
                    byteCount: Int64, audioSHA256: String,
                    onProgress: @Sendable @escaping (ScarecrowProgress) -> Void) async throws -> ScarecrowUploadResult {
            uploads += 1
            return .init(sessionID: sessionID, manifestDigest: "synthetic", chunkRecordName: "synthetic", manifestRecordName: "synthetic")
        }
        func recordingAssetURL(sessionID: String) async throws -> URL {
            guard let archiveURL else { throw ScarecrowRecordingLibraryError.assetUnavailable(sessionID) }
            return archiveURL
        }
    }

    func testClosingIntentRelaunchNeverAuthorizesReadOrCommit() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let original = intent(root) // Deliberately no audio file: no read is allowed.
        let first = ScarecrowCaptureEnrollment(directory: root)
        try first.persist(original)
        let restored = ScarecrowCaptureEnrollment(directory: root)
        try restored.restore()
        XCTAssertEqual(restored.intents[session], original)
        let uploader = Uploader()
        do { _ = try await restored.enroll(original, uploader: uploader); XCTFail("Closing intent was enrolled") } catch { }
        XCTAssertEqual(uploader.commits, 0)
        XCTAssertTrue(restored.pendingSaves.isEmpty)
    }

    func testFailedFinalizedIntentWriteRetainsMarkerAndStableEvents() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let original = intent(root)
        try assets(original)
        let first = ScarecrowCaptureEnrollment(directory: root)
        try first.persist(original)
        let trace = PersistenceTrace()
        trace.failingName = original.audioURL.appendingPathExtension("enrollment").lastPathComponent
        let failing = ScarecrowCaptureEnrollment(directory: root, durability: .init(didPersist: trace.persisted))
        XCTAssertThrowsError(try failing.finalize(original, outcome: .complete, eventsAsset: original.eventsAsset))
        XCTAssertEqual(failing.pendingSaves.first?.eventsAsset, original.eventsAsset)
        XCTAssertTrue(FileManager.default.fileExists(atPath: original.audioURL.appendingPathExtension("incomplete").path))
        let relaunched = ScarecrowCaptureEnrollment(directory: root)
        try relaunched.restore()
        XCTAssertEqual(relaunched.pendingSaves.first?.eventsAsset, original.eventsAsset)
    }

    func testAssetAndJournalFailuresRetainEvidenceAndRetryOneMatchingRow() async throws {
        for boundary in ["audio.wav", "iphone_events.jsonl", "recording_library.json"] {
            let root = try directory()
            defer { try? FileManager.default.removeItem(at: root) }
            let original = intent(root)
            try assets(original)
            let trace = PersistenceTrace()
            let library = ScarecrowRecordingLibrary(libraryDirectory: root.appendingPathComponent("Library"),
                durability: .init(didPersist: trace.persisted))
            try await library.start()
            let enrollment = ScarecrowCaptureEnrollment(directory: root)
            let finalized = try enrollment.finalize(original, outcome: .complete, eventsAsset: original.eventsAsset)
            trace.failingName = boundary
            let uploader = Uploader(library: library)
            do { _ = try await enrollment.enroll(finalized, uploader: uploader); XCTFail("Injected persistence failure was ignored") } catch { }
            XCTAssertEqual(enrollment.pendingSaves.count, 1)
            XCTAssertTrue(FileManager.default.fileExists(atPath: original.audioURL.appendingPathExtension("incomplete").path))
            trace.failingName = nil
            let relaunched = ScarecrowCaptureEnrollment(directory: root)
            try relaunched.restore()
            let restored = try XCTUnwrap(relaunched.pendingSaves.first)
            let reopenedLibrary = ScarecrowRecordingLibrary(libraryDirectory: root.appendingPathComponent("Library"),
                durability: .init(didPersist: trace.persisted))
            try await reopenedLibrary.start()
            _ = try await relaunched.enroll(restored, uploader: Uploader(library: reopenedLibrary))
            let records = await reopenedLibrary.allRecords()
            XCTAssertEqual(records.count, 1)
            XCTAssertEqual(records.first?.sessionID, session)
            let ordered = trace.snapshot
            let journal = try XCTUnwrap(ordered.lastIndex(of: "recording_library.json"))
            XCTAssertLessThan(try XCTUnwrap(ordered.firstIndex(of: "audio.wav")), journal)
            XCTAssertLessThan(try XCTUnwrap(ordered.firstIndex(of: "iphone_events.jsonl")), journal)
            XCTAssertTrue(FileManager.default.fileExists(atPath: original.audioURL.path), "Task 1.3 still needs staging")
            XCTAssertFalse(FileManager.default.fileExists(atPath: original.audioURL.appendingPathExtension("enrollment").path))
        }
    }

    func testIncompleteEnrollmentRetainsJournalGenerationAndIntent() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let original = intent(root)
        try assets(original)
        let enrollment = ScarecrowCaptureEnrollment(directory: root)
        let outcome = ScarecrowSpeechCloseOutcome(
            microphone: .stopped, audio: .durablyClosed,
            speech: .incomplete(reason: "Speech recovery is pending."))
        let pending = try enrollment.finalize(original, outcome: outcome, eventsAsset: original.eventsAsset)
        let stage = try installReferencedReplayStage(for: pending)
        let uploader = Uploader()
        var prepared = false

        let enrolled = try await enrollment.enroll(pending, uploader: uploader) { prepared = true }

        XCTAssertFalse(enrolled)
        XCTAssertFalse(prepared, "Incomplete speech must not enter delivery packaging.")
        XCTAssertEqual(uploader.incomplete, [true])
        XCTAssertEqual(enrollment.pendingSaves, [pending])
        XCTAssertTrue(FileManager.default.fileExists(atPath: original.audioURL.path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: original.audioURL.appendingPathExtension("incomplete").path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: ScarecrowCaptureJournal.journalURL(for: original.audioURL).path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: stage.path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: original.audioURL.appendingPathExtension("enrollment").path))
    }

    func testDeliveryOrStagingValidationFailureRetainsJournalGenerationAndIntent() async throws {
        for failure in ["delivery", "staging"] {
            let root = try directory()
            defer { try? FileManager.default.removeItem(at: root) }
            let original = intent(root)
            try assets(original)
            let enrollment = ScarecrowCaptureEnrollment(directory: root)
            let finalized = try enrollment.finalize(original, outcome: .complete, eventsAsset: original.eventsAsset)
            let stage = try installReferencedReplayStage(for: finalized)
            let uploader = Uploader()
            if failure == "staging" {
                uploader.releaseCaptureStaging = true
                let archiveURL = root.appendingPathComponent("archive.wav")
                var archiveBytes = Data(repeating: 42, count: 192 * 1024)
                archiveBytes[archiveBytes.count - 1] = 43
                try archiveBytes.write(to: archiveURL)
                try Data(repeating: 42, count: archiveBytes.count).write(to: original.audioURL)
                uploader.archiveURL = archiveURL
            }

            do {
                _ = try await enrollment.enroll(finalized, uploader: uploader) {
                    if failure == "delivery" { throw CocoaError(.fileWriteUnknown) }
                }
                XCTFail("Injected \(failure) failure was ignored")
            } catch { }

            XCTAssertEqual(enrollment.pendingSaves, [finalized])
            XCTAssertTrue(FileManager.default.fileExists(atPath: original.audioURL.path))
            XCTAssertTrue(FileManager.default.fileExists(atPath: ScarecrowCaptureJournal.journalURL(for: original.audioURL).path))
            XCTAssertTrue(FileManager.default.fileExists(atPath: stage.path))
            XCTAssertTrue(FileManager.default.fileExists(atPath: original.audioURL.appendingPathExtension("enrollment").path))
        }
    }

    private func installReferencedReplayStage(
        for intent: ScarecrowCaptureEnrollmentIntent
    ) throws -> URL {
        let journal = ScarecrowCaptureJournal(
            audioURL: intent.audioURL, sessionID: intent.sessionID, createdAt: intent.createdAt)
        try journal.recordAudioClosed(frameCount: 1, uncovered: [])
        let stage = intent.audioURL.deletingLastPathComponent().appendingPathComponent(
            ".\(intent.audioURL.lastPathComponent).catch-up.test.jsonl")
        try Data("{}\n".utf8).write(to: stage)
        var state = journal.state
        state.replayTranscriptURL = stage
        state.replayTranscriptSessionID = intent.sessionID
        state.replayTranscriptDigest = String(repeating: "a", count: 64)
        state.replayTranscriptCount = 1
        try journal.commit(state)
        return stage
    }

    func testExplicitDiscardRetiresOnlyItsClosingIntentAndReleasesCaptureAdmission() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let uploader = Uploader()
        let factory = Factory()
        let model = ScarecrowiOSViewModel(account: Account(), microphone: Microphone(),
            recorderFactory: factory, uploader: uploader, fileDirectory: root,
            sessionIDProvider: { self.session })
        await model.refreshPreflight()
        model.startRecording()
        let recorder = try XCTUnwrap(factory.recorders.first)
        recorder.outcome = .unavailable
        try Data(repeating: 0, count: 44).write(to: recorder.url)
        try Data("open".utf8).write(to: recorder.url.appendingPathExtension("incomplete"))
        let unrelated = root.appendingPathComponent("unrelated.enrollment")
        // Created after discovery so it cannot be mistaken for a valid intent.
        await model.stopRecordingAndUpload()
        try Data("preserve unrelated evidence".utf8).write(to: unrelated)
        XCTAssertFalse(model.isReadyToRecord)
        XCTAssertEqual(model.incompleteCaptureForRecovery, recorder.url)
        await model.recoverIncompleteCapture(.discard)
        XCTAssertTrue(model.isReadyToRecord)
        XCTAssertNil(model.incompleteCaptureForRecovery)
        XCTAssertFalse(FileManager.default.fileExists(atPath: recorder.url.path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: recorder.url.appendingPathExtension("incomplete").path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: recorder.url.appendingPathExtension("enrollment").path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: unrelated.path))
        XCTAssertEqual(uploader.commits, 0)
    }

    func testIncompleteSpeechAndRecoveredPrefixRemainLocalOnly() throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let original = intent(root)
        let subject = ScarecrowCaptureEnrollment(directory: root)
        let missing = ScarecrowSpeechCloseOutcome(microphone: .stopped, audio: .durablyClosed,
            speech: .incomplete(reason: "No analyzer"))
        XCTAssertFalse(try subject.finalize(original, outcome: missing, eventsAsset: original.eventsAsset).speechFinalized)
        let prefix = ScarecrowSpeechCloseOutcome(microphone: .stopped, audio: .durablyClosed,
            speech: .finalized, preResumeCaptureOffsetSeconds: 2)
        XCTAssertFalse(try subject.finalize(original, outcome: prefix, eventsAsset: original.eventsAsset).speechFinalized)
        XCTAssertThrowsError(try subject.finalize(original, outcome: .unavailable, eventsAsset: original.eventsAsset))
    }

    final class Account: ScarecrowiOSAccountProviding {
        func accountState() async -> ScarecrowiOSAccountState { .unavailable }
    }
    final class Microphone: ScarecrowiOSMicrophoneProviding {
        func currentState() -> ScarecrowiOSMicrophoneState { .authorized }
        func requestAccess() async -> ScarecrowiOSMicrophoneState { .authorized }
    }
    final class Recorder: ScarecrowiOSAudioRecording {
        var isRecording = false
        var closeCount = 0
        var closeGate: CheckedContinuation<Void, Never>?
        var holdClose = false
        let url: URL
        var outcome = ScarecrowSpeechCloseOutcome.complete
        init(url: URL) { self.url = url }
        func start() throws { isRecording = true }
        func stop() { isRecording = false }
        func close() async -> ScarecrowSpeechCloseOutcome {
            closeCount += 1
            if holdClose { await withCheckedContinuation { closeGate = $0 } }
            stop()
            if outcome.isAudioProvenClosed { try? Data(repeating: 7, count: 128).write(to: url) }
            return outcome
        }
    }
    final class Factory: ScarecrowiOSAudioRecorderProviding {
        var recorders: [Recorder] = []
        func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
            let recorder = Recorder(url: url)
            recorders.append(recorder)
            return recorder
        }
    }

    func testPermanentSaveFailuresPermitAnotherCaptureAndRetryWithoutMicrophone() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let uploader = Uploader()
        uploader.fail = true
        let factory = Factory()
        let model = ScarecrowiOSViewModel(account: Account(), microphone: Microphone(),
            recorderFactory: factory, uploader: uploader, fileDirectory: root)
        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        XCTAssertEqual(model.pendingSaveCount, 1)
        XCTAssertTrue(model.isReadyToRecord)
        for _ in 0..<3 { await model.retryPendingSaves() }
        XCTAssertEqual(model.pendingSaveCount, 1)
        XCTAssertEqual(factory.recorders.count, 1)
        let render = ImageRenderer(content: ScarecrowiOSContentView(model: model).frame(width: 320, height: 568))
        XCTAssertNotNil(render.uiImage, "Pending notice and Start must render at a small phone size")
        model.startRecording()
        XCTAssertEqual(model.captureState, .recording)
        XCTAssertEqual(model.pendingSaveCount, 1)
        uploader.fail = false
        await model.retryPendingSaves()
        XCTAssertEqual(model.pendingSaveCount, 0)
        XCTAssertEqual(model.captureState, .recording)
        XCTAssertEqual(factory.recorders.count, 2)
        XCTAssertEqual(factory.recorders[0].closeCount, 1)
        await model.stopRecordingAndUpload()
    }

    func testStopSaveOverlappingRetryEnrollsAndDeliversExactlyOnce() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let uploader = Uploader()
        uploader.holdCommit = true
        let factory = Factory()
        let model = ScarecrowiOSViewModel(account: Account(), microphone: Microphone(),
            recorderFactory: factory, uploader: uploader, fileDirectory: root)
        await model.refreshPreflight()
        model.startRecording()
        let stop = Task { await model.stopRecordingAndUpload() }
        for _ in 0..<1000 where uploader.commitGate == nil { await Task.yield() }
        guard let gate = uploader.commitGate else { stop.cancel(); return XCTFail("Save did not reach commit") }
        await model.retryPendingSaves()
        XCTAssertEqual(uploader.commits, 1)
        uploader.holdCommit = false
        gate.resume()
        await stop.value
        for _ in 0..<1000 where uploader.uploads == 0 { await Task.yield() }
        await model.retryPendingSaves()
        XCTAssertEqual(uploader.commits, 1)
        XCTAssertEqual(uploader.uploads, 1)
        XCTAssertEqual(model.pendingSaveCount, 0)
    }

    func testPackageReadFailureRetainsExactIntentAndRetryDoesNotReopenMicrophone() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let uploader = Uploader()
        uploader.removeAudioAfterCommit = true
        let factory = Factory()
        let model = ScarecrowiOSViewModel(account: Account(), microphone: Microphone(),
            recorderFactory: factory, uploader: uploader, fileDirectory: root)
        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        XCTAssertEqual(model.pendingSaveCount, 1)
        XCTAssertNotNil(model.pendingSaveError)
        XCTAssertTrue(model.isReadyToRecord)
        XCTAssertEqual(uploader.uploads, 0)
        let recorder = try XCTUnwrap(factory.recorders.first)
        let intentURL = recorder.url.appendingPathExtension("enrollment")
        let retained = try Data(contentsOf: intentURL)
        let exactIntent = try JSONDecoder().decode(ScarecrowCaptureEnrollmentIntent.self, from: retained)
        XCTAssertTrue(exactIntent.audioProvenClosed)
        uploader.removeAudioAfterCommit = false
        try Data(repeating: 7, count: 128).write(to: recorder.url)
        await model.retryPendingSaves()
        for _ in 0..<1000 where uploader.uploads == 0 { await Task.yield() }
        XCTAssertEqual(model.pendingSaveCount, 0)
        XCTAssertNil(model.pendingSaveError)
        XCTAssertEqual(factory.recorders.count, 1)
        XCTAssertEqual(recorder.closeCount, 1)
        XCTAssertEqual(uploader.committedEvents[0], uploader.committedEvents[1])
        XCTAssertEqual(uploader.uploads, 1)
    }

    func testOldSaveFailureCannotReplaceNewCapturePresentation() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let uploader = Uploader()
        uploader.holdCommit = true
        uploader.fail = true
        let factory = Factory()
        let model = ScarecrowiOSViewModel(account: Account(), microphone: Microphone(),
            recorderFactory: factory, uploader: uploader, fileDirectory: root)
        await model.refreshPreflight()
        model.startRecording()
        let stop = Task { await model.stopRecordingAndUpload() }
        for _ in 0..<1000 where uploader.commitGate == nil { await Task.yield() }
        guard let gate = uploader.commitGate else { stop.cancel(); return XCTFail("Save did not reach commit") }
        model.startRecording()
        XCTAssertEqual(factory.recorders.count, 2)
        gate.resume()
        await stop.value
        XCTAssertEqual(model.captureState, .recording)
        XCTAssertEqual(model.deliveryState, .idle)
        XCTAssertNil(model.errorMessage)
        XCTAssertEqual(model.pendingSaveCount, 1)
        XCTAssertNotNil(model.pendingSaveError)
    }

    func testRetiredIntentCannotBeEnrolledAgain() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let original = intent(root)
        try assets(original)
        let subject = ScarecrowCaptureEnrollment(directory: root)
        let finalized = try subject.finalize(original, outcome: .complete, eventsAsset: original.eventsAsset)
        let uploader = Uploader()
        let first = try await subject.enroll(finalized, uploader: uploader)
        let stale = try await subject.enroll(finalized, uploader: uploader)
        XCTAssertTrue(first)
        XCTAssertFalse(stale)
        XCTAssertEqual(uploader.commits, 1)
    }

    func testDuplicateStopCoalescesAndUnprovenCloseNeverReadsMissingAudio() async throws {
        let root = try directory()
        defer { try? FileManager.default.removeItem(at: root) }
        let uploader = Uploader()
        let factory = Factory()
        let model = ScarecrowiOSViewModel(account: Account(), microphone: Microphone(),
            recorderFactory: factory, uploader: uploader, fileDirectory: root)
        await model.refreshPreflight()
        model.startRecording()
        let recorder = try XCTUnwrap(factory.recorders.first)
        recorder.holdClose = true
        recorder.outcome = .unavailable
        let first = Task { await model.stopRecordingAndUpload() }
        for _ in 0..<100 where recorder.closeGate == nil { await Task.yield() }
        guard let gate = recorder.closeGate else { first.cancel(); return XCTFail("Close did not reach its gate") }
        await model.stopRecordingAndUpload()
        XCTAssertEqual(recorder.closeCount, 1)
        gate.resume()
        await first.value
        XCTAssertEqual(uploader.commits, 0)
        XCTAssertEqual(uploader.uploads, 0)
        XCTAssertFalse(model.isReadyToRecord)
        XCTAssertFalse(FileManager.default.fileExists(atPath: recorder.url.path))
    }
}
