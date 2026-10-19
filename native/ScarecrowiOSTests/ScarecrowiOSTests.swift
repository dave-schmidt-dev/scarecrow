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

    func testNearbyRefreshExposesStoredPeerNameAndLegacyPairState() throws {
        let namedSuite = "scarecrow-ios-named-pair-\(UUID().uuidString)"
        let namedDefaults = try XCTUnwrap(UserDefaults(suiteName: namedSuite))
        defer { namedDefaults.removePersistentDomain(forName: namedSuite) }
        let namedKeychain = ScarecrowNearbyKeychain(
            service: "com.zerodelta.scarecrow.tests.\(UUID().uuidString)",
            defaults: namedDefaults,
            useVolatileStore: true)
        let identity = ScarecrowInstallIdentity.make()
        let namedPair = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerDisplayName: "Studio Mac",
            peerPublicIdentity: identity.publicKeyRaw)
        try namedKeychain.savePair(namedPair)
        defer { try? namedKeychain.removePair(namedPair.pairID) }
        XCTAssertEqual(try namedKeychain.selectedPair(), namedPair)
        let namedModel = ScarecrowiOSNearbyViewModel(
            keychain: namedKeychain, defaults: namedDefaults, defaultDisplayName: "iPhone")
        XCTAssertEqual(namedModel.peerDisplayName, "Studio Mac")
        XCTAssertEqual(namedModel.peerInstallID, identity.installID)

        let legacySuite = "scarecrow-ios-legacy-pair-\(UUID().uuidString)"
        let legacyDefaults = try XCTUnwrap(UserDefaults(suiteName: legacySuite))
        defer { legacyDefaults.removePersistentDomain(forName: legacySuite) }
        let legacyKeychain = ScarecrowNearbyKeychain(
            service: "com.zerodelta.scarecrow.tests.\(UUID().uuidString)",
            defaults: legacyDefaults,
            useVolatileStore: true)
        let legacyPair = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerPublicIdentity: identity.publicKeyRaw)
        try legacyKeychain.savePair(legacyPair)
        defer { try? legacyKeychain.removePair(legacyPair.pairID) }
        let legacyModel = ScarecrowiOSNearbyViewModel(
            keychain: legacyKeychain, defaults: legacyDefaults, defaultDisplayName: "iPhone")
        XCTAssertNil(legacyModel.peerDisplayName)
        XCTAssertEqual(namedModel.state, .paired)
        XCTAssertEqual(legacyModel.state, .paired)
        XCTAssertEqual(namedModel.status, "Paired. Send recordings when your Mac is nearby.")
        XCTAssertEqual(legacyModel.status, namedModel.status)
    }

    func testLocalDisplayNamePersistsAndIsForwardedToPairing() async throws {
        let suiteName = "scarecrow-ios-local-name-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let keychain = ScarecrowNearbyKeychain(
            service: "com.zerodelta.scarecrow.tests.\(UUID().uuidString)",
            defaults: defaults,
            useVolatileStore: true)
        let identity = ScarecrowInstallIdentity.make()
        let pair = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerPublicIdentity: identity.publicKeyRaw)
        let client = PairingClient(pair: pair)
        let model = ScarecrowiOSNearbyViewModel(
            keychain: keychain,
            defaults: defaults,
            client: client,
            defaultDisplayName: "iPhone")
        model.setLocalDisplayName("  Dave\u{202E}’s iPhone  ")
        XCTAssertEqual(model.localDisplayName, "Dave’s iPhone")
        XCTAssertEqual(
            defaults.string(forKey: ScarecrowiOSNearbyViewModel.localDisplayNameDefaultsKey),
            "Dave’s iPhone")

        let restored = ScarecrowiOSNearbyViewModel(
            keychain: keychain,
            defaults: defaults,
            client: client,
            defaultDisplayName: "Generic iPhone")
        XCTAssertEqual(restored.localDisplayName, "Dave’s iPhone")
        restored.startPairing()
        for _ in 0..<20 where client.receivedDisplayName == nil { await Task.yield() }
        XCTAssertEqual(client.receivedDisplayName, "Dave’s iPhone")
    }

    func testFieldSignalVisibleFixturesCoverEveryRequiredState() {
        let expected: [ScarecrowDesign.FieldSignalState] = [
            .idle, .recording, .paused, .processing,
            .pending, .degraded, .interrupted, .error,
        ]

        XCTAssertEqual(ScarecrowDesign.fieldSignalFixtures, expected)
        XCTAssertEqual(expected.map(\.label), [
            "IDLE", "RECORDING", "PAUSED", "PROCESSING",
            "PENDING", "DEGRADED", "INTERRUPTED", "ERROR",
        ])
        for state in ScarecrowDesign.fieldSignalFixtures {
            XCTAssertFalse(state.label.isEmpty)
            XCTAssertFalse(state.title.isEmpty)
            XCTAssertFalse(state.defaultDetail.isEmpty)
            XCTAssertEqual(state.label, state.rawValue.uppercased())
        }
    }

    func testIOSRootNavigationExposesOnlyCaptureRecordingsAndSettings() {
        XCTAssertEqual(
            ScarecrowiOSRootDestination.allCases,
            [.capture, .recordings, .settings])
        XCTAssertEqual(
            ScarecrowiOSRootDestination.allCases.map(\.sharedDestination),
            [.capture, .recordings, .settings])
        XCTAssertEqual(
            ScarecrowiOSRootDestination.allCases.map(\.navigationIdentifier),
            ["scarecrow.nav.capture", "scarecrow.nav.recordings", "scarecrow.nav.settings"])
        XCTAssertEqual(
            ScarecrowiOSRootDestination.allCases.map(\.pageIdentifier),
            ["scarecrow.page.capture", "scarecrow.page.recordings", "scarecrow.page.settings"])
        XCTAssertTrue(ScarecrowiOSRootDestination.allCases.allSatisfy { !$0.symbolName.isEmpty })
        XCTAssertEqual(
            ScarecrowiOSSettingsSurface.allCases.map(\.accessibilityIdentifier),
            ["scarecrow.settings.access", "scarecrow.settings.nearbyTransfer"])
    }

    func testSharedDestinationMetadataDescribesAllCrossPlatformSurfaces() {
        XCTAssertEqual(
            ScarecrowDesign.Destination.allCases.map(\.title),
            ["Capture", "Recordings", "Settings"])
        XCTAssertTrue(ScarecrowDesign.Destination.allCases.allSatisfy { !$0.symbolName.isEmpty })
    }

    func testIOSSettingsRendersTheSharedThreeCardContractInOrder() {
        XCTAssertEqual(
            ScarecrowiOSContentView.settingsCards.map(\.title),
            ["Device & transfer", "Recordings", "Access"])
        XCTAssertEqual(ScarecrowiOSContentView.settingsCards.count, 3)
    }

    func testIdleCaptureGuideLeavesTheViewportWhenCaptureStarts() {
        XCTAssertTrue(ScarecrowiOSContentView.showsIdleCaptureGuide(for: .idle))
        XCTAssertFalse(ScarecrowiOSContentView.showsIdleCaptureGuide(for: .recording))
        XCTAssertFalse(ScarecrowiOSContentView.showsIdleCaptureGuide(for: .failure(message: "Capture failed")))
    }

    func testIdleCaptureGuideUsesViewportFillingResponsiveLargeType() throws {
        let sourceURL = try XCTUnwrap(
            Bundle(for: Self.self).url(forResource: "ScarecrowiOSContentView", withExtension: "swift"))
        let source = try String(contentsOf: sourceURL, encoding: .utf8)

        XCTAssertTrue(source.contains("@ScaledMetric(relativeTo: .largeTitle)"))
        XCTAssertTrue(source.contains("GeometryReader { geometry in"))
        XCTAssertTrue(source.contains("geometry.size.width * 0.16"))
        XCTAssertTrue(source.contains(".frame(maxWidth: .infinity, maxHeight: .infinity)"))
    }

    func testStartPolicyRejectsDuplicateStartsAndStaleAnimationCompletion() {
        var policy = ScarecrowCaptureActionPolicy()
        let deadline = Date(timeIntervalSinceReferenceDate: 100)

        XCTAssertEqual(policy.handle(.startTapped(reduceMotion: false, watchdogDeadline: deadline)), [
            .beginCollapseAnimation(attempt: 1),
            .scheduleWatchdog(attempt: 1),
        ])
        XCTAssertTrue(policy.isPending)
        XCTAssertEqual(policy.currentAttempt, 1)
        XCTAssertEqual(policy.handle(.startTapped(reduceMotion: false, watchdogDeadline: deadline)), [])
        XCTAssertEqual(policy.handle(.animationCompleted(attempt: 99)), [])
        XCTAssertEqual(policy.handle(.animationCompleted(attempt: 1)), [
            .requestRecorderHandoff(attempt: 1),
        ])
        XCTAssertEqual(policy.handle(.animationCompleted(attempt: 1)), [])
        XCTAssertEqual(policy.handle(.recorderHandoff(attempt: 1, captureIsIdle: true)), [.startRecorder])
        XCTAssertFalse(policy.isPending)
    }

    func testStartPolicyReduceMotionHandsOffWithoutAnimation() {
        var policy = ScarecrowCaptureActionPolicy()
        let deadline = Date(timeIntervalSinceReferenceDate: 100)

        XCTAssertEqual(policy.handle(.startTapped(reduceMotion: true, watchdogDeadline: deadline)), [
            .collapseImmediately,
            .requestRecorderHandoff(attempt: 1),
        ])
        XCTAssertEqual(policy.handle(.recorderHandoff(attempt: 1, captureIsIdle: true)), [.startRecorder])
        XCTAssertFalse(policy.isPending)
    }

    func testStartPolicyWatchdogOnlyRecoversItsCurrentAttemptBeforeDeadline() {
        var policy = ScarecrowCaptureActionPolicy()
        let deadline = Date(timeIntervalSinceReferenceDate: 100)
        _ = policy.handle(.startTapped(reduceMotion: false, watchdogDeadline: deadline))

        XCTAssertEqual(policy.handle(.watchdogExpired(attempt: 0, now: deadline.addingTimeInterval(-1))), [])
        XCTAssertTrue(policy.isPending)
        XCTAssertEqual(policy.handle(.watchdogExpired(attempt: 1, now: deadline.addingTimeInterval(-1))), [
            .requestRecorderHandoff(attempt: 1),
        ])
        XCTAssertEqual(policy.handle(.recorderHandoff(attempt: 1, captureIsIdle: true)), [.startRecorder])
        XCTAssertFalse(policy.isPending)

        _ = policy.handle(.startTapped(reduceMotion: false, watchdogDeadline: deadline))
        XCTAssertEqual(policy.handle(.watchdogExpired(attempt: 2, now: deadline)), [])
        XCTAssertFalse(policy.isPending)
    }

    func testStartPolicyDoesNotStartWhenRecorderHandoffFindsCaptureActive() {
        var policy = ScarecrowCaptureActionPolicy()
        let deadline = Date(timeIntervalSinceReferenceDate: 100)
        _ = policy.handle(.startTapped(reduceMotion: true, watchdogDeadline: deadline))

        XCTAssertEqual(policy.handle(.recorderHandoff(attempt: 1, captureIsIdle: false)), [])
        XCTAssertFalse(policy.isPending)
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

    private func makeModel(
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

    func testDefaultCaptureDirectoryUsesApplicationSupportInsteadOfTemporaryStorage() async throws {
        let factory = RecorderFactory()
        let sessionID = UUID().uuidString.lowercased()
        let directory = ScarecrowiOSViewModel.activeCaptureDirectory
        let audioURL = directory.appendingPathComponent("scarecrow-\(sessionID).wav")
        defer {
            try? FileManager.default.removeItem(at: audioURL)
            try? FileManager.default.removeItem(at: audioURL.appendingPathExtension("incomplete"))
        }
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: factory,
            uploader: Uploader(.succeed),
            sessionIDProvider: { sessionID })

        await model.refreshPreflight()
        model.startRecording()

        let recordedURL = try XCTUnwrap(factory.lastRecorder?.url)
        let applicationSupportDirectory = try XCTUnwrap(FileManager.default.urls(
            for: .applicationSupportDirectory,
            in: .userDomainMask
        ).first)
        XCTAssertEqual(recordedURL.deletingLastPathComponent(), directory)
        XCTAssertTrue(FileManager.default.fileExists(atPath: directory.path))
        XCTAssertTrue(
            directory.standardizedFileURL.path.hasPrefix(applicationSupportDirectory.standardizedFileURL.path)
        )
        XCTAssertFalse(
            directory.standardizedFileURL.path.hasPrefix(
                FileManager.default.temporaryDirectory.standardizedFileURL.path
            )
        )
    }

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

    private func makeRecoveryDirectory() throws -> URL {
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

    func testUnavailableAccountAndOfflineDeliveryDoNotBlockLocalRecording() async {
        let uploader = Uploader(.failOnce)
        let (model, _, directory) = makeModel(accountState: .unavailable, uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        XCTAssertTrue(model.isReadyToRecord)
        model.startRecording()
        XCTAssertEqual(model.captureState, .recording)
        XCTAssertTrue(uploader.calls.isEmpty)
    }

    func testUnavailableAccountRestoresLocalPreparationAndRecordings() async {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(accountState: .unavailable, uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }

        await model.refreshPreflight()

        XCTAssertEqual(uploader.prepareCount, 1)
        XCTAssertEqual(uploader.recordingPackagesCount, 1)
    }

    func testRetryUploadUsesNearbyDeliveryWithoutAnAvailableAccount() async {
        let account = Account(.available)
        let uploader = Uploader(.failOnce)
        let factory = RecorderFactory()
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-tests-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = ScarecrowiOSViewModel(
            account: account,
            microphone: Microphone(.authorized),
            recorderFactory: factory,
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: { "stable-session" },
            dateProvider: { Date(timeIntervalSince1970: 100) })

        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        account.state = .unavailable
        await model.refreshPreflight()
        await model.retryUpload()
        await waitForDeliveryToFinish(on: model)

        XCTAssertEqual(uploader.calls.count, 2)
        XCTAssertEqual(model.deliveryState, .success(sessionID: "stable-session"))
        XCTAssertFalse(model.canRetry)
    }

    func testDeniedMicrophoneBlocksRecording() async {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(microphoneState: .denied, uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        XCTAssertEqual(model.captureState, .failure(message: "Microphone access is required. Use Allow Microphone, then try again."))
    }

    func testExplicitStopClosesBeforeHashAndUpload() async {
        let uploader = Uploader(.succeed)
        let (model, factory, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        XCTAssertEqual(model.captureState, .recording)
        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        XCTAssertEqual(factory.lastRecorder?.stopCount, 1)
        XCTAssertFalse(factory.lastRecorder?.isRecording ?? true)
        XCTAssertEqual(model.deliveryState, .success(sessionID: "stable-session"))
        XCTAssertEqual(uploader.calls.count, 1)
        XCTAssertEqual(uploader.calls.first?.sessionID, "stable-session")
        XCTAssertEqual(model.progress?.message, "Transferred directly to the paired Mac")
    }

    func testIncompleteSpeechStopCommitsAudioAndPermitsAnotherRecording() async throws {
        let directory = try makeRecoveryDirectory()
        defer { try? FileManager.default.removeItem(at: directory) }
        let factory = IncompleteRecorderFactory()
        let uploader = RecordingLibraryUploader(
            libraryDirectory: directory.appendingPathComponent("RecordingLibrary", isDirectory: true))
        let sessionIDs = [
            "00000000-0000-4000-8000-000000000901",
            "00000000-0000-4000-8000-000000000902",
        ]
        var nextSessionIndex = 0
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: factory,
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: {
                defer { nextSessionIndex += 1 }
                return sessionIDs[nextSessionIndex]
            })

        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()

        let libraryRecords = try await uploader.recordingLibraryRecords()
        let records = try XCTUnwrap(libraryRecords)
        let committed = try XCTUnwrap(records.first { $0.sessionID == sessionIDs[0] })
        XCTAssertTrue(committed.isIncomplete)
        XCTAssertEqual(model.captureState, .idle)
        XCTAssertEqual(
            model.deliveryState,
            .failure(
                sessionID: sessionIDs[0],
                message: "Recording audio was saved locally, but transcription is incomplete: Analyzer unavailable"))
        XCTAssertFalse(model.canRetry)

        model.startRecording()
        XCTAssertEqual(model.captureState, .recording)
        XCTAssertEqual(factory.recorders.count, 2)
    }

    func testNewRecordingCanStartWhilePriorUploadIsStalled() async {
        let uploader = Uploader(.succeed)
        await uploader.holdUpload(sessionID: "session-a")
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-delivery-overlap-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionIDs = ["session-a", "session-b"]
        var nextSessionIndex = 0
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: RecorderFactory(),
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: {
                defer { nextSessionIndex += 1 }
                return sessionIDs[nextSessionIndex]
            })

        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        for _ in 0..<100 where uploader.calls.isEmpty { await Task.yield() }
        XCTAssertEqual(uploader.calls.map(\.sessionID), ["session-a"])
        XCTAssertEqual(model.captureState, .idle)

        model.startRecording()
        XCTAssertEqual(model.captureState, .recording)
        await uploader.releaseUpload(sessionID: "session-a")
    }

    func testLateSuccessfulUploadIsFencedFromNewCaptureState() async {
        let uploader = Uploader(.succeed)
        await uploader.holdUpload(sessionID: "session-a")
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-delivery-success-fence-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionIDs = ["session-a", "session-b"]
        var nextSessionIndex = 0
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: RecorderFactory(),
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: {
                defer { nextSessionIndex += 1 }
                return sessionIDs[nextSessionIndex]
            })

        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        for _ in 0..<100 where uploader.calls.isEmpty { await Task.yield() }
        model.startRecording()
        let refreshCountBeforeRelease = uploader.recordingPackagesCount
        await uploader.releaseUpload(sessionID: "session-a")
        await waitForStaleUploadResolution(
            sessionID: "session-a",
            uploader: uploader,
            refreshCountBeforeRelease: refreshCountBeforeRelease)

        XCTAssertEqual(model.captureState, .recording)
        XCTAssertEqual(model.deliveryState, .idle)
    }

    func testLateFailedUploadIsFencedFromNewCaptureState() async {
        let uploader = Uploader(.failOnce)
        await uploader.holdUpload(sessionID: "session-a")
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-delivery-failure-fence-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let sessionIDs = ["session-a", "session-b"]
        var nextSessionIndex = 0
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: RecorderFactory(),
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: {
                defer { nextSessionIndex += 1 }
                return sessionIDs[nextSessionIndex]
            })

        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        for _ in 0..<100 where uploader.calls.isEmpty { await Task.yield() }
        model.startRecording()
        let refreshCountBeforeRelease = uploader.recordingPackagesCount
        await uploader.releaseUpload(sessionID: "session-a")
        await waitForStaleUploadResolution(
            sessionID: "session-a",
            uploader: uploader,
            refreshCountBeforeRelease: refreshCountBeforeRelease)

        XCTAssertEqual(model.captureState, .recording)
        XCTAssertEqual(model.deliveryState, .idle)
    }

    func testRefreshForNewCaptureResetsCaptureStateToIdle() async {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        XCTAssertEqual(model.deliveryState, .success(sessionID: "stable-session"))

        model.refreshForNewCapture()

        XCTAssertEqual(model.captureState, .idle)
    }

    func testRetryUsesStableSessionIDAndSurfacesProgress() async {
        let uploader = Uploader(.failOnce)
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        XCTAssertTrue(model.canRetry)
        XCTAssertEqual(model.progress?.phase, .complete)
        await model.retryUpload()
        await waitForDeliveryToFinish(on: model)
        XCTAssertEqual(model.deliveryState, .success(sessionID: "stable-session"))
        XCTAssertEqual(uploader.calls.map(\.sessionID), ["stable-session", "stable-session"])
        XCTAssertEqual(uploader.progressPhases, Self.expectedProgressPhases + Self.expectedProgressPhases)
    }

    func testElapsedTickerAdvancesDuringRecording() async throws {
        var now = Date(timeIntervalSince1970: 100)
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(uploader: uploader, dateProvider: { now })
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        now = now.addingTimeInterval(1.5)
        try await Task.sleep(for: .milliseconds(250))
        XCTAssertGreaterThanOrEqual(model.elapsedSeconds, 1.0)
        await model.stopRecordingAndUpload()
    }

    func testRecordingRemainsActiveBeyondThirtySeconds() async throws {
        var now = Date(timeIntervalSince1970: 100)
        let uploader = Uploader(.succeed)
        let (model, factory, directory) = makeModel(uploader: uploader, dateProvider: { now })
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()

        now = now.addingTimeInterval(31.5)
        try await Task.sleep(for: .milliseconds(250))

        XCTAssertGreaterThan(model.elapsedSeconds, 30)
        XCTAssertEqual(model.captureState, .recording)
        XCTAssertEqual(factory.lastRecorder?.stopCount, 0)
        XCTAssertTrue(uploader.calls.isEmpty)
        await model.stopRecordingAndUpload()
    }

    func testExplicitStopAfterThirtySecondsCompletesUploadWithoutCancellation() async throws {
        var now = Date(timeIntervalSince1970: 100)
        let uploader = Uploader(.succeed)
        let (model, factory, directory) = makeModel(uploader: uploader, dateProvider: { now })
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        now = now.addingTimeInterval(31.5)
        try await Task.sleep(for: .milliseconds(250))

        XCTAssertGreaterThan(model.elapsedSeconds, 30)
        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)

        XCTAssertGreaterThan(model.elapsedSeconds, 30)
        XCTAssertEqual(factory.lastRecorder?.stopCount, 1)
        XCTAssertEqual(model.deliveryState, .success(sessionID: "stable-session"))
        XCTAssertNil(model.errorMessage)
        XCTAssertEqual(uploader.calls.count, 1)
    }

    func testPauseResumeAndLocalLiveSignalsUseRecorderProtocol() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-live-tests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let factory = RecorderWithPauseFactory()
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: factory,
            uploader: Uploader(.succeed),
            fileDirectory: directory,
            sessionIDProvider: { "live-session" })

        await model.refreshPreflight()
        model.startRecording()
        let recorder = try XCTUnwrap(factory.lastRecorder)
        recorder.onPeak?(0.75)
        recorder.onTranscripts?([
            .init(text: "local words", startSeconds: 0, endSeconds: 1, isFinal: false),
        ])
        try await Task.sleep(for: .milliseconds(20))
        XCTAssertEqual(model.audioLevelMeter, 0.75)
        XCTAssertEqual(model.liveTranscripts.map(\.text), ["local words"])

        model.pauseRecording()
        XCTAssertTrue(model.isRecordingPaused)
        XCTAssertTrue(recorder.isPaused)
        model.resumeRecording()
        XCTAssertFalse(model.isRecordingPaused)
        XCTAssertFalse(recorder.isPaused)
        await model.stopRecordingAndUpload()
    }

    func testElapsedTimeExcludesPauseAndResumesFromAccumulatedDuration() async throws {
        var now = Date(timeIntervalSince1970: 100)
        let uploader = Uploader(.succeed)
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-ios-pause-time-tests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let factory = RecorderWithPauseFactory()
        let model = ScarecrowiOSViewModel(
            account: Account(.available),
            microphone: Microphone(.authorized),
            recorderFactory: factory,
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: { "pause-time-session" },
            dateProvider: { now })

        await model.refreshPreflight()
        model.startRecording()
        now = now.addingTimeInterval(10.5)
        model.pauseRecording()
        XCTAssertEqual(model.elapsedSeconds, 10.5, accuracy: 0.001)

        now = now.addingTimeInterval(20)
        try await Task.sleep(for: .milliseconds(250))
        XCTAssertEqual(model.elapsedSeconds, 10.5, accuracy: 0.001)

        model.resumeRecording()
        now = now.addingTimeInterval(4.25)
        try await Task.sleep(for: .milliseconds(250))
        XCTAssertEqual(model.elapsedSeconds, 14.75, accuracy: 0.001)
        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        XCTAssertEqual(model.deliveryState, .success(sessionID: "pause-time-session"))
    }

    func testFinalSpokenCommandsApplyOnceAndAreHiddenFromDisplay() async throws {
        let (model, _, directory) = makeModel(uploader: Uploader(.succeed))
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()

        let commands = [
            ("Scarecrow speakers: Dave and Sean", 1.0),
            ("Scarecrow, context: this is a client call", 2.0),
            ("Scarecrow task: Send summary", 3.0),
            ("Scarecrow note: Follow up", 4.0),
            ("Scarecrow title: Field interview", 5.0),
        ]
        for (text, start) in commands {
            let volatile = ScarecrowSpeechTranscript(
                text: text, startSeconds: start, endSeconds: start + 0.5, isFinal: false)
            let final = ScarecrowSpeechTranscript(
                text: text, startSeconds: start, endSeconds: start + 0.5, isFinal: true)
            model.receiveTranscripts([volatile])
            model.receiveTranscripts([final])
            model.receiveTranscripts([final])
        }

        XCTAssertEqual(model.annotationSpeakerHints, "Dave and Sean")
        XCTAssertEqual(model.annotationContext, "this is a client call")
        XCTAssertEqual(model.annotationTasks, "Send summary")
        XCTAssertEqual(model.annotationNotes, "Follow up")
        XCTAssertEqual(model.recordingName, "Field interview")
        XCTAssertEqual(model.liveTranscriptDisplayText, "")
        XCTAssertEqual(model.lastSpokenCommandConfirmation, "Captured title")

        for fragment in ["Scarecrow,", "Scarecrow, con", "Scarecrow context:"] {
            model.receiveTranscripts([
                .init(text: fragment, startSeconds: 5.5, endSeconds: 5.75, isFinal: false),
            ])
            XCTAssertEqual(model.liveTranscriptDisplayText, "")
        }
        model.receiveTranscripts([
            .init(text: "Scarecrow stood in the field", startSeconds: 5.5, endSeconds: 5.75, isFinal: false),
        ])
        XCTAssertEqual(model.liveTranscriptDisplayText, "Scarecrow stood in the field")
        model.receiveTranscripts([
            .init(text: "Scarecrow task", startSeconds: 5.5, endSeconds: 5.75, isFinal: true),
        ])
        XCTAssertEqual(model.liveTranscriptDisplayText, "Scarecrow task")

        model.receiveTranscripts([
            .init(text: "ordinary spoken words", startSeconds: 6, endSeconds: 7, isFinal: true),
            .init(text: "Scarecrow note hidden control", startSeconds: 7, endSeconds: 8, isFinal: true),
        ])
        XCTAssertEqual(model.liveTranscriptDisplayText, "ordinary spoken words")
        XCTAssertEqual(model.annotationNotes, "hidden control")
    }

    func testFinalTranscriptCorrectionsMaterializeOnlyTheLatestHalfOpenRange() async throws {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()

        model.receiveTranscripts([.init(text: "first", startSeconds: 1, endSeconds: 4, isFinal: true)])
        model.receiveTranscripts([.init(text: "second", startSeconds: 1, endSeconds: 4, isFinal: true)])
        model.receiveTranscripts([.init(text: "shifted", startSeconds: 2, endSeconds: 5, isFinal: true)])
        model.receiveTranscripts([.init(text: "shrunk", startSeconds: 2, endSeconds: 3, isFinal: true)])

        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        let events = try XCTUnwrap(uploader.committedEvents.first?.events)
        let transcripts = events.filter { $0.kind == .transcriptSegment }
        XCTAssertEqual(transcripts.map(\.text), ["shrunk"])
        XCTAssertEqual(
            transcripts.first?.metadata?[ScarecrowEventMetadataKey.captureOffsetMilliseconds],
            transcripts.first?.metadata?[ScarecrowEventMetadataKey.rangeStartMilliseconds])
        XCTAssertEqual(transcripts.first?.metadata?[ScarecrowEventMetadataKey.rangeStartMilliseconds], "2000")
        XCTAssertEqual(transcripts.first?.metadata?[ScarecrowEventMetadataKey.rangeEndMilliseconds], "3000")
    }

    func testNilCloseRetainsAcceptedFinalsAndStopsAfterEveryFrozenEvent() async throws {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        model.receiveTranscripts([.init(text: "durable final", startSeconds: 0, endSeconds: 1, isFinal: true)])
        model.receiveTranscripts([.init(text: "Scarecrow title: Accepted title", startSeconds: 1, endSeconds: 2, isFinal: true)])

        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        let events = try XCTUnwrap(uploader.committedEvents.first?.events)
        XCTAssertEqual(events.filter { $0.kind == .transcriptSegment }.map(\.text), [
            "durable final", "Scarecrow title: Accepted title",
        ])
        XCTAssertEqual(events.last?.lifecycleEvent, "recording_stopped")
        XCTAssertEqual(events.filter { $0.kind == .context }.compactMap(\.text), ["Accepted title"])
    }

    func testSpokenCommandDoesNotCreateDuplicateTerminalEditorEvent() async throws {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.startRecording()
        let command = ScarecrowSpeechTranscript(
            text: "Scarecrow note: one durable note", startSeconds: 1, endSeconds: 2, isFinal: true)
        model.receiveTranscripts([command])
        model.receiveTranscripts([command])

        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)
        let events = try XCTUnwrap(uploader.committedEvents.first?.events)
        XCTAssertEqual(events.filter { $0.kind == .note }.compactMap(\.text), ["one durable note"])
        XCTAssertEqual(events.last?.lifecycleEvent, "recording_stopped")
    }

    func testAnnotationsAreAttachedToAutomaticUpload() async throws {
        let uploader = Uploader(.succeed)
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        model.recordingName = "Field interview"
        model.annotationNotes = "Follow up tomorrow"
        model.annotationContext = "Client site"
        model.annotationTasks = "Send summary\n\nArchive audio"
        model.annotationSpeakerHints = "Alice\nBob"
        model.startRecording()
        XCTAssertEqual(model.recordingName, "Field interview")
        XCTAssertEqual(model.annotationNotes, "Follow up tomorrow")
        XCTAssertEqual(model.annotationContext, "Client site")
        XCTAssertEqual(model.annotationTasks, "Send summary\n\nArchive audio")
        XCTAssertEqual(model.annotationSpeakerHints, "Alice\nBob")

        await model.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: model)

        let events = try XCTUnwrap(uploader.committedEvents.first?.events)
        XCTAssertEqual(events.map(\.kind), [
            .lifecycle, .context, .note, .context, .task, .task, .speakerHint, .speakerHint, .lifecycle,
        ])
        XCTAssertEqual(events.compactMap(\.text), [
            "Field interview", "Follow up tomorrow", "Client site", "Send summary", "Archive audio",
        ])
        XCTAssertEqual(events.compactMap(\.speakerName), ["Alice", "Bob"])
        XCTAssertEqual(events.compactMap(\.lifecycleEvent), ["recording_started", "recording_stopped"])
        XCTAssertEqual(model.recordingName, "")
        XCTAssertEqual(model.annotationNotes, "")
        XCTAssertEqual(model.annotationContext, "")
        XCTAssertEqual(model.annotationTasks, "")
        XCTAssertEqual(model.annotationSpeakerHints, "")
    }

    func testAnnotationDraftsAreRetainedAfterUploadFailure() async {
        let uploadFailure = Uploader(.failOnce)
        let (uploadModel, _, uploadDirectory) = makeModel(uploader: uploadFailure)
        defer { try? FileManager.default.removeItem(at: uploadDirectory) }
        await uploadModel.refreshPreflight()
        populateDrafts(on: uploadModel)
        uploadModel.startRecording()
        await uploadModel.stopRecordingAndUpload()
        await waitForDeliveryToFinish(on: uploadModel)
        assertDraftsAreRetained(on: uploadModel)
    }

    func testAnnotationDraftsAreRetainedAfterPreparationFailure() async {
        let preparationFailure = Uploader(.succeed)
        let emptyRecorderFactory = RecorderFactory(writesAudio: false)
        let (preparationModel, _, preparationDirectory) = makeModel(
            uploader: preparationFailure,
            factory: emptyRecorderFactory)
        defer { try? FileManager.default.removeItem(at: preparationDirectory) }
        await preparationModel.refreshPreflight()
        populateDrafts(on: preparationModel)
        preparationModel.startRecording()
        await preparationModel.stopRecordingAndUpload()
        assertDraftsAreRetained(on: preparationModel)
    }

    func testRetryingPersistedUploadDoesNotClearUnrelatedAnnotationDrafts() async {
        let uploader = Uploader(.succeed)
        let failed = ScarecrowOutboxRecord(
            sessionID: "00000000-0000-4000-8000-000000000099",
            createdAt: Date(timeIntervalSince1970: 30),
            audioByteCount: 800,
            audioSHA256: String(repeating: "b", count: 64),
            state: .failed,
            lastError: "Offline")
        uploader.packages = [failed]
        let (model, _, directory) = makeModel(uploader: uploader)
        defer { try? FileManager.default.removeItem(at: directory) }
        await model.refreshPreflight()
        populateDrafts(on: model)

        await model.retryUpload(sessionID: failed.sessionID)

        XCTAssertEqual(uploader.persistedRetrySessionIDs, [failed.sessionID])
        assertDraftsAreRetained(on: model)
    }

    private func populateDrafts(on model: ScarecrowiOSViewModel) {
        model.recordingName = "Field interview"
        model.annotationNotes = "Follow up tomorrow"
        model.annotationContext = "Client site"
        model.annotationTasks = "Send summary\n\nArchive audio"
        model.annotationSpeakerHints = "Alice\nBob"
    }

    private func assertDraftsAreRetained(on model: ScarecrowiOSViewModel) {
        XCTAssertEqual(model.recordingName, "Field interview")
        XCTAssertEqual(model.annotationNotes, "Follow up tomorrow")
        XCTAssertEqual(model.annotationContext, "Client site")
        XCTAssertEqual(model.annotationTasks, "Send summary\n\nArchive audio")
        XCTAssertEqual(model.annotationSpeakerHints, "Alice\nBob")
    }

    private func waitForDeliveryToFinish(on model: ScarecrowiOSViewModel) async {
        for _ in 0..<100 {
            guard case .uploading = model.deliveryState else { return }
            await Task.yield()
        }
    }

    private func waitForStaleUploadResolution(
        sessionID: String,
        uploader: Uploader,
        refreshCountBeforeRelease: Int
    ) async {
        for _ in 0..<100 where
            !uploader.completedUploadSessionIDs.contains(sessionID) ||
                uploader.recordingPackagesCount == refreshCountBeforeRelease {
            await Task.yield()
        }
    }

    func testDecibelMeterMakesSpeechVisibleWithoutInflatingSilence() {
        XCTAssertEqual(ScarecrowAudioMeter.displayLevel(forLinearPeak: 0), 0)
        XCTAssertEqual(ScarecrowAudioMeter.displayLevel(forLinearPeak: 0.001), 0, accuracy: 0.001)
        XCTAssertEqual(ScarecrowAudioMeter.displayLevel(forLinearPeak: 0.05), 0.566, accuracy: 0.01)
        XCTAssertEqual(ScarecrowAudioMeter.displayLevel(forLinearPeak: 0.10), 0.667, accuracy: 0.01)
        XCTAssertEqual(ScarecrowAudioMeter.displayLevel(forLinearPeak: 1), 1, accuracy: 0.001)
        XCTAssertEqual(ScarecrowAudioMeter.displayLevel(forLinearPeak: .nan), 0)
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

    private static var expectedProgressPhases: [ScarecrowProgress.Phase] {
        [.validating, .stagingManifest, .savingChunk, .savingManifest, .complete]
    }
}
