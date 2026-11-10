import CryptoKit
import Foundation
@testable @_spi(Testing) import ScarecrowShared
import XCTest
@_spi(Testing) import ScarecrowiOS

private actor UploadGate {
    private var heldSessionIDs: Set<String> = []
    private var continuations: [String: [CheckedContinuation<Void, Never>]] = [:]

    func hold(sessionID: String) {
        heldSessionIDs.insert(sessionID)
    }

    func release(sessionID: String) {
        heldSessionIDs.remove(sessionID)
        let waiters = continuations.removeValue(forKey: sessionID) ?? []
        for waiter in waiters { waiter.resume() }
    }

    func waitIfHeld(sessionID: String) async {
        guard heldSessionIDs.contains(sessionID) else { return }
        await withCheckedContinuation { continuation in
            continuations[sessionID, default: []].append(continuation)
        }
    }
}

@MainActor
final class ScarecrowiOSTests: XCTestCase {
    final class PairingClient: ScarecrowNearbyPairing, @unchecked Sendable {
        let pair: ScarecrowNearbyPairRecord
        var receivedDisplayName: String?

        init(pair: ScarecrowNearbyPairRecord) { self.pair = pair }

        func pair(
            displayName: String?,
            timeout: TimeInterval,
            onStatus: @MainActor @Sendable @escaping (String) -> Void,
            approval: @MainActor @Sendable @escaping (String) async -> Bool
        ) async throws -> ScarecrowNearbyPairRecord {
            receivedDisplayName = displayName
            return pair
        }
    }

    final class Account: ScarecrowiOSAccountProviding {
        var state: ScarecrowiOSAccountState
        init(_ state: ScarecrowiOSAccountState) { self.state = state }
        func accountState() async -> ScarecrowiOSAccountState { state }
    }

    final class Microphone: ScarecrowiOSMicrophoneProviding {
        var state: ScarecrowiOSMicrophoneState
        init(_ state: ScarecrowiOSMicrophoneState) { self.state = state }
        func currentState() -> ScarecrowiOSMicrophoneState { state }
        func requestAccess() async -> ScarecrowiOSMicrophoneState { state }
    }

    final class Recorder: ScarecrowiOSAudioRecording {
        private(set) var isRecording = false
        private(set) var url: URL
        private let writesAudio: Bool
        private(set) var stopCount = 0
        private var closeOutcome = ScarecrowSpeechCloseOutcome.unavailable

        init(url: URL, writesAudio: Bool = true) {
            self.url = url
            self.writesAudio = writesAudio
        }

        func start() throws {
            isRecording = true
        }

        func stop() {
            guard isRecording else { return }
            isRecording = false
            stopCount += 1
            guard writesAudio else {
                closeOutcome = .init(microphone: .stopped, audio: .zeroSamples,
                    speech: .incomplete(reason: "Synthetic recorder produced no audio."))
                return
            }
            do {
                try Data([82, 73, 70, 70, 1, 2, 3, 4]).write(to: url, options: .atomic)
                closeOutcome = .complete
            } catch {
                closeOutcome = .init(microphone: .stopped, audio: .failed(reason: error.localizedDescription),
                    speech: .incomplete(reason: "Synthetic audio write failed."))
            }
        }

        func close() async -> ScarecrowSpeechCloseOutcome {
            stop()
            return closeOutcome
        }
    }

    final class RecorderWithPause: ScarecrowiOSLiveAudioRecording {
        private(set) var isRecording = false
        private let url: URL
        private(set) var stopCount = 0
        private var closeOutcome = ScarecrowSpeechCloseOutcome.unavailable
        private(set) var isPaused = false
        var onTranscripts: (@Sendable ([ScarecrowSpeechTranscript]) -> Void)?
        var onPeak: (@Sendable (Double) -> Void)?

        init(url: URL) { self.url = url }

        func start() throws {
            isRecording = true
        }

        func stop() {
            guard isRecording else { return }
            isRecording = false
            stopCount += 1
            do {
                try Data([82, 73, 70, 70, 1, 2, 3, 4]).write(to: url, options: .atomic)
                closeOutcome = .complete
            } catch {
                closeOutcome = .init(microphone: .stopped, audio: .failed(reason: error.localizedDescription),
                    speech: .incomplete(reason: "Synthetic audio write failed."))
            }
        }

        func close() async -> ScarecrowSpeechCloseOutcome {
            stop()
            return closeOutcome
        }

        func pause() { isPaused = true }

        func resume() throws { isPaused = false }
    }

    final class RecorderWithPauseFactory: ScarecrowiOSAudioRecorderProviding {
        private(set) var lastRecorder: RecorderWithPause?

        func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
            let recorder = RecorderWithPause(url: url)
            lastRecorder = recorder
            return recorder
        }
    }

    final class RecoveredRecorder: ScarecrowiOSLiveAudioRecording {
        private(set) var isRecording = false
        private let url: URL
        private let marker: URL
        var onTranscripts: (@Sendable ([ScarecrowSpeechTranscript]) -> Void)?
        var onPeak: (@Sendable (Double) -> Void)?

        init(url: URL) {
            self.url = url
            marker = url.appendingPathExtension("incomplete")
        }

        func start() throws { isRecording = true }
        func pause() {}
        func resume() throws {}

        func stop() {
            isRecording = false
        }

        func close() async -> ScarecrowSpeechCloseOutcome {
            isRecording = false
            let handle = try? FileHandle(forWritingTo: url)
            try? handle?.seekToEnd()
            try? handle?.write(contentsOf: Data([5, 6, 7, 8]))
            try? handle?.close()
            try? FileManager.default.removeItem(at: marker)
            return .complete
        }
    }

    final class RecorderFactory: ScarecrowiOSAudioRecorderProviding {
        private(set) var lastRecorder: Recorder?
        private let writesAudio: Bool

        init(writesAudio: Bool = true) {
            self.writesAudio = writesAudio
        }

        func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
            let recorder = Recorder(url: url, writesAudio: writesAudio)
            lastRecorder = recorder
            return recorder
        }
    }

    final class IncompleteRecorder: ScarecrowiOSAudioRecording {
        private(set) var isRecording = false
        private let url: URL

        init(url: URL) { self.url = url }

        func start() throws { isRecording = true }

        func stop() { isRecording = false }

        func close() async -> ScarecrowSpeechCloseOutcome {
            isRecording = false
            try? Data([82, 73, 70, 70, 1, 2, 3, 4]).write(to: url, options: .atomic)
            return .init(
                microphone: .stopped,
                audio: .durablyClosed,
                speech: .incomplete(reason: "Analyzer unavailable"))
        }
    }

    final class IncompleteRecorderFactory: ScarecrowiOSAudioRecorderProviding {
        private(set) var recorders: [IncompleteRecorder] = []

        func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
            let recorder = IncompleteRecorder(url: url)
            recorders.append(recorder)
            return recorder
        }
    }

    final class Uploader: @unchecked Sendable, ScarecrowiOSUploadProviding {
        enum Behavior: Equatable {
            case succeed
            case failOnce
        }

        var behavior: Behavior
        var packages: [ScarecrowOutboxRecord] = []
        var catalogFailure: Error?
        private(set) var prepareCount = 0
        private(set) var recordingPackagesCount = 0
        private(set) var persistedRetrySessionIDs: [String] = []
        private(set) var calls: [(sessionID: String, byteCount: Int64, digest: String, recorderWasClosed: Bool)] = []
        private(set) var committedEvents: [ScarecrowEventsAsset] = []
        private(set) var progressPhases: [ScarecrowProgress.Phase] = []
        private(set) var completedUploadSessionIDs: [String] = []
        private let uploadGate = UploadGate()

        init(_ behavior: Behavior) { self.behavior = behavior }

        func holdUpload(sessionID: String) async {
            await uploadGate.hold(sessionID: sessionID)
        }

        func releaseUpload(sessionID: String) async {
            await uploadGate.release(sessionID: sessionID)
        }

        func prepare() async throws {
            prepareCount += 1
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
            let data = try Data(contentsOf: audioURL)
            let actual = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            calls.append((sessionID, byteCount, audioSHA256, true))
            await uploadGate.waitIfHeld(sessionID: sessionID)
            let phases = ScarecrowiOSTests.expectedProgressPhases
            for phase in phases {
                progressPhases.append(phase)
                let message = phase == .complete ? "Transferred directly to the paired Mac" : phase.rawValue
                let update = ScarecrowProgress(phase: phase, message: message, fraction: 0.5)
                DispatchQueue.global(qos: .userInitiated).sync {
                    onProgress(update)
                }
            }
            if behavior == .failOnce {
                behavior = .succeed
                completedUploadSessionIDs.append(sessionID)
                throw ScarecrowCloudError.transport("offline")
            }
            XCTAssertEqual(Int64(data.count), byteCount)
            XCTAssertEqual(actual, audioSHA256)
            completedUploadSessionIDs.append(sessionID)
            return .init(
                sessionID: sessionID,
                manifestDigest: actual,
                chunkRecordName: "chunk-(sessionID)-(actual.prefix(16))-0",
                manifestRecordName: "manifest-(sessionID)")
        }

        func recordingPackages() async throws -> [ScarecrowOutboxRecord] {
            recordingPackagesCount += 1
            if let catalogFailure { throw catalogFailure }
            return packages
        }

        func commitRecordingToLibrary(
            sessionID: String,
            createdAt: Date,
            audioURL: URL,
            displayTitle: String?,
            details: String?,
            isIncomplete: Bool,
            eventsAsset: ScarecrowEventsAsset?
        ) async throws {
            if let eventsAsset { committedEvents.append(eventsAsset) }
        }

        func retryPersistedUpload(
            sessionID: String,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
        ) async throws -> ScarecrowUploadResult? {
            persistedRetrySessionIDs.append(sessionID)
            let result = ScarecrowUploadResult(
                sessionID: sessionID,
                manifestDigest: String(repeating: "c", count: 64),
                chunkRecordName: "chunk-\(sessionID)",
                manifestRecordName: "manifest-\(sessionID)")
            onProgress(.init(phase: .complete, message: "Retry complete", fraction: 1))
            return result
        }
    }

    final class RecordingLibraryUploader: @unchecked Sendable, ScarecrowiOSUploadProviding {
        private let library: ScarecrowRecordingLibrary

        init(libraryDirectory: URL) {
            library = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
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
            throw ScarecrowCloudError.transport("RecordingLibraryUploader does not support upload()")
        }

        func recordingLibraryRecords() async throws -> [ScarecrowRecordingLibraryRecord]? {
            try await library.start()
            return await library.allRecords()
        }

        func commitRecordingToLibrary(
            sessionID: String,
            createdAt: Date,
            audioURL: URL,
            displayTitle: String?,
            details: String?
        ) async throws {
            try await commitRecordingToLibrary(
                sessionID: sessionID,
                createdAt: createdAt,
                audioURL: audioURL,
                displayTitle: displayTitle,
                details: details,
                isIncomplete: false)
        }

        func commitRecordingToLibrary(
            sessionID: String,
            createdAt: Date,
            audioURL: URL,
            displayTitle: String?,
            details: String?,
            isIncomplete: Bool
        ) async throws {
            try await library.start()
            _ = try await library.commitLocalRecording(
                sessionID: sessionID,
                createdAt: createdAt,
                audioSourceURL: audioURL,
                displayTitle: displayTitle,
                details: details,
                isIncomplete: isIncomplete)
        }

        func commitRecordingToLibrary(
            sessionID: String,
            createdAt: Date,
            audioURL: URL,
            displayTitle: String?,
            details: String?,
            isIncomplete: Bool,
            eventsAsset: ScarecrowEventsAsset?
        ) async throws {
            try await library.start()
            _ = try await library.commitLocalRecording(
                sessionID: sessionID,
                createdAt: createdAt,
                audioSourceURL: audioURL,
                displayTitle: displayTitle,
                details: details,
                isIncomplete: isIncomplete,
                eventsAsset: eventsAsset)
        }

        func recordingAssetURL(sessionID: String) async throws -> URL {
            try await library.validatedAssetURL(for: sessionID)
        }
    }

    func makeModel(
        accountState: ScarecrowiOSAccountState = .available,
        microphoneState: ScarecrowiOSMicrophoneState = .authorized,
        uploader: Uploader,
        factory: RecorderFactory = RecorderFactory(),
        directory: URL? = nil,
        dateProvider: @escaping () -> Date = { Date(timeIntervalSince1970: 100) }
    ) -> (ScarecrowiOSViewModel, RecorderFactory, URL) {
        let directory = directory ?? FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-tests-(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let model = ScarecrowiOSViewModel(
            account: Account(accountState),
            microphone: Microphone(microphoneState),
            recorderFactory: factory,
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: { "stable-session" },
            dateProvider: dateProvider)
        return (model, factory, directory)
    }

    static var expectedProgressPhases: [ScarecrowProgress.Phase] {
        [.validating, .stagingManifest, .savingChunk, .savingManifest, .complete]
    }
}
