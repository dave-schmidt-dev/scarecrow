import AVFoundation
import Combine
import CryptoKit
import Foundation
import ScarecrowShared
import SwiftUI
import UIKit

public enum ScarecrowiOSAccountState: Equatable, Sendable {
    case checking
    case available
    case unavailable
}

public enum ScarecrowiOSMicrophoneState: Equatable, Sendable {
    case unknown
    case authorized
    case denied
}

public enum ScarecrowiOSCaptureState: Equatable, Sendable {
    case idle
    case recording
    case failure(message: String)
}

public enum ScarecrowiOSDeliveryState: Equatable, Sendable {
    case idle
    case uploading(sessionID: String)
    case success(sessionID: String)
    case failure(sessionID: String?, message: String)
}

@MainActor
public final class ScarecrowiOSNearbyViewModel: ObservableObject {
    public static let localDisplayNameDefaultsKey = "ScarecrowNearby.localDisplayName"
    public enum State: Equatable {
        case notPaired, discovering, confirming(String), paired, deniedOrUnavailable(String)
    }

    @Published public private(set) var state: State = .notPaired
    @Published public private(set) var status = "No Mac paired"
    @Published public private(set) var pairedAt: Date?
    @Published public private(set) var lastSeenAt: Date?
    @Published public private(set) var peerInstallID: String?
    @Published public private(set) var peerDisplayName: String?
    @Published public private(set) var localDisplayName: String
    @Published public private(set) var localDisplayNameDraft: String
    private let keychain: ScarecrowNearbyKeychain
    private let client: any ScarecrowNearbyPairing
    private let defaults: UserDefaults
    private let fallbackDisplayName: String
    private var approval: CheckedContinuation<Bool, Never>?

    public init(
        keychain: ScarecrowNearbyKeychain = .init(service: "com.zerodelta.scarecrow.ios.nearby"),
        defaults: UserDefaults = .standard,
        client: (any ScarecrowNearbyPairing)? = nil,
        defaultDisplayName: String? = nil
    ) {
        self.keychain = keychain
        self.client = client ?? ScarecrowNearbyPairingClient(keychain: keychain)
        self.defaults = defaults
        self.fallbackDisplayName = ScarecrowNearbyPairingOffer.normalizedDisplayName(
            defaultDisplayName ?? UIDevice.current.name) ?? "iPhone"
        let savedDisplayName = ScarecrowNearbyPairingOffer.normalizedDisplayName(
            defaults.string(forKey: Self.localDisplayNameDefaultsKey)) ?? fallbackDisplayName
        self.localDisplayName = savedDisplayName
        self.localDisplayNameDraft = savedDisplayName
        defaults.set(savedDisplayName, forKey: Self.localDisplayNameDefaultsKey)
        refresh()
    }

    public func updateLocalDisplayNameDraft(_ value: String) {
        localDisplayNameDraft = value
    }

    public func commitLocalDisplayNameDraft() {
        setLocalDisplayName(localDisplayNameDraft)
    }

    public func setLocalDisplayName(_ value: String) {
        localDisplayName = ScarecrowNearbyPairingOffer.normalizedDisplayName(value) ?? fallbackDisplayName
        localDisplayNameDraft = localDisplayName
        defaults.set(localDisplayName, forKey: Self.localDisplayNameDefaultsKey)
    }

    public func refresh() {
        if let pair = try? keychain.selectedPair() {
            applyPair(pair)
            status = "Paired. Send recordings when your Mac is nearby."
        } else {
            state = .notPaired
            pairedAt = nil
            lastSeenAt = nil
            peerInstallID = nil
            peerDisplayName = nil
            status = "No Mac paired"
        }
    }

    @_spi(Testing) public func applyPair(_ pair: ScarecrowNearbyPairRecord) {
        state = .paired
        pairedAt = pair.pairedAt
        lastSeenAt = ScarecrowNearbyContactStore.lastSeen(pairID: pair.pairID)
        peerInstallID = pair.peerInstallID
        peerDisplayName = pair.peerDisplayName
    }

    public func startPairing() {
        commitLocalDisplayNameDraft()
        approval?.resume(returning: false); approval = nil
        state = .discovering
        status = "Discovering a Mac in pairing mode"
        Task {
            do {
                _ = try await client.pair(
                    displayName: localDisplayName,
                    timeout: ScarecrowNearbyConstants.pairingWindow,
                    onStatus: { [weak self] message in self?.status = message }) { [weak self] code in
                    guard let self else { return false }
                    self.state = .confirming(code)
                    return await withCheckedContinuation { self.approval = $0 }
                }
                refresh()
            } catch {
                state = .deniedOrUnavailable(error.localizedDescription)
                status = error.localizedDescription
            }
        }
    }

    public func confirm() { approval?.resume(returning: true); approval = nil }
    public func deny() { approval?.resume(returning: false); approval = nil }

    public func forget() {
        approval?.resume(returning: false); approval = nil
        if let pairs = try? keychain.loadPairs() { pairs.forEach { ScarecrowNearbyContactStore.remove(pairID: $0.pairID); try? keychain.removePair($0.pairID) } }
        state = .notPaired
        pairedAt = nil
        lastSeenAt = nil
        peerInstallID = nil
        peerDisplayName = nil
        status = "Pair forgotten. Direct transfer credentials were removed."
    }
}

@MainActor
public protocol ScarecrowiOSAccountProviding {
    func accountState() async -> ScarecrowiOSAccountState
}

@MainActor
public protocol ScarecrowiOSMicrophoneProviding {
    func currentState() -> ScarecrowiOSMicrophoneState
    func requestAccess() async -> ScarecrowiOSMicrophoneState
}

@MainActor
public protocol ScarecrowiOSAudioRecording: AnyObject {
    var isRecording: Bool { get }
    func start() throws
    func stop()
    func close() async -> ScarecrowSpeechCloseOutcome
}

public extension ScarecrowiOSAudioRecording {
    /// Existing recorder implementations only know how to stop synchronously.
    /// They remain usable in tests and integrations while live capture provides
    /// the stronger asynchronous close acknowledgement.
    func close() async -> ScarecrowSpeechCloseOutcome {
        stop()
        return .unavailable
    }
}

@MainActor
public protocol ScarecrowiOSLiveAudioRecording: ScarecrowiOSAudioRecording {
    var onTranscripts: (@Sendable ([ScarecrowSpeechTranscript]) -> Void)? { get set }
    var onPeak: (@Sendable (Double) -> Void)? { get set }
    func pause()
    func resume() throws
}

extension ScarecrowSpeechEngine: ScarecrowiOSLiveAudioRecording {}

@MainActor
public protocol ScarecrowiOSAudioRecorderProviding {
    func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording
}

public enum ScarecrowAudioMeter {
    /// Maps a linear PCM peak into a display level using a -60 dB noise floor.
    public static func displayLevel(forLinearPeak peak: Double) -> Double {
        guard peak.isFinite, peak > 0 else { return 0 }
        let decibels = 20 * log10(min(peak, 1))
        return min(max((decibels + 60) / 60, 0), 1)
    }
}

public enum ScarecrowAnnotationAction: String, CaseIterable, Identifiable, Sendable {
    case speaker
    case context
    case task
    case note

    public var id: String { rawValue }
    public var title: String { rawValue.capitalized }
    public var accessibilityIdentifier: String { "scarecrow.annotationAction.\(rawValue)" }
    public var symbolName: String {
        switch self {
        case .speaker: return "person.wave.2"
        case .context: return "text.quote"
        case .task: return "checkmark.circle"
        case .note: return "note.text"
        }
    }
}

public enum ScarecrowSpokenAnnotationName: String, CaseIterable, Equatable, Sendable {
    case speakers
    case context
    case task
    case note
    case title

    public var confirmationName: String { rawValue }
}

public struct ScarecrowSpokenAnnotationCommand: Equatable, Sendable {
    public let name: ScarecrowSpokenAnnotationName
    public let value: String

    /// Recognizes only `Scarecrow <name> <value>`. Speech punctuation around
    /// the wake word and command is ignored, matching is case-insensitive, and
    /// repeated whitespace is collapsed into one deterministic value.
    public static func parse(_ text: String) -> Self? {
        let words = text.split(whereSeparator: { $0.isWhitespace }).map(String.init)
        guard words.count >= 3,
              commandToken(words[0]).localizedCaseInsensitiveCompare("Scarecrow") == .orderedSame,
              let name = ScarecrowSpokenAnnotationName.allCases.first(where: {
                  $0.rawValue.localizedCaseInsensitiveCompare(commandToken(words[1])) == .orderedSame
              }) else { return nil }
        return .init(name: name, value: words.dropFirst(2).joined(separator: " "))
    }

    /// Returns true only while a transcript is a complete command or an
    /// unambiguous prefix of one, so volatile control fragments stay hidden.
    public static func isCommandOrPrefix(_ text: String) -> Bool {
        let words = text.split(whereSeparator: { $0.isWhitespace }).map(String.init)
        guard let first = words.first,
              commandToken(first).localizedCaseInsensitiveCompare("Scarecrow") == .orderedSame else {
            return false
        }
        guard words.count >= 2 else { return true }
        let candidate = commandToken(words[1]).lowercased()
        guard !candidate.isEmpty,
              ScarecrowSpokenAnnotationName.allCases.contains(where: {
                  $0.rawValue.hasPrefix(candidate)
              }) else { return false }
        return words.count == 2 || parse(text) != nil
    }

    private static func commandToken(_ token: String) -> String {
        token.trimmingCharacters(in: .punctuationCharacters)
    }
}

@MainActor
public final class ScarecrowiOSViewModel: ObservableObject {
    /// The durable staging area for an active capture before it is committed to
    /// the recording library. This is deliberately separate from the library:
    /// a process termination must leave the WAV and its `.incomplete` marker
    /// available for recovery instead of relying on temporary storage.
    public static var activeCaptureDirectory: URL {
        let fileManager = FileManager.default
        guard let applicationSupportDirectory = fileManager.urls(
            for: .applicationSupportDirectory,
            in: .userDomainMask
        ).first else {
            preconditionFailure("Application Support directory is unavailable")
        }
        let directory = applicationSupportDirectory
            .appendingPathComponent("Scarecrow", isDirectory: true)
            .appendingPathComponent("ActiveCaptures", isDirectory: true)
        try? fileManager.createDirectory(at: directory, withIntermediateDirectories: true)
        return directory
    }

    @Published public private(set) var accountState: ScarecrowiOSAccountState = .checking
    @Published public private(set) var microphoneState: ScarecrowiOSMicrophoneState = .unknown
    @Published public private(set) var captureState: ScarecrowiOSCaptureState = .idle
    @Published public private(set) var deliveryState: ScarecrowiOSDeliveryState = .idle
    @Published public private(set) var progress: ScarecrowProgress?
    @Published public private(set) var elapsedSeconds: TimeInterval = 0
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var canRetry = false
    @Published public private(set) var liveTranscripts: [ScarecrowSpeechTranscript] = []
    @Published public private(set) var audioLevelMeter: Double = 0.0
    @Published public private(set) var recordings: [ScarecrowRecordingCatalogItem] = []
    @Published public private(set) var recordingCatalogState: ScarecrowRecordingCatalogState = .loading
    @Published public private(set) var isRecordingPaused = false
    @Published public private(set) var lastSpokenCommandConfirmation: String?
    /// A capture discovered during app initialization. It remains pending until
    /// the person using the app chooses how to recover it.
    @Published public private(set) var incompleteCaptureForRecovery: URL?
    /// True while a sequential drain of pending recordings is running.
    @Published public private(set) var isDeliveringPending = false
    @Published public var annotationNotes: String = ""
    @Published public var annotationContext: String = ""
    @Published public var annotationTasks: String = ""
    @Published public var annotationSpeakerHints: String = ""
    @Published public var recordingName: String = ""

    private let account: any ScarecrowiOSAccountProviding
    private let microphone: any ScarecrowiOSMicrophoneProviding
    private let recorderFactory: any ScarecrowiOSAudioRecorderProviding
    private let uploader: any ScarecrowiOSUploadProviding
    private let backgroundTasks: any ScarecrowBackgroundTasking
    private var pendingDeliveryTask: Task<Void, Never>?
    private let fileDirectory: URL
    private let sessionIDProvider: () -> String
    private let dateProvider: () -> Date
    private let recoveredRecorderProvider: (URL) throws -> any ScarecrowiOSLiveAudioRecording
    private var recorder: (any ScarecrowiOSAudioRecording)?
    private lazy var enrollment = ScarecrowCaptureEnrollment(directory: fileDirectory)
    @Published public private(set) var pendingSaveCount = 0
    @Published public private(set) var pendingSaveError: String?
    @Published public private(set) var isRetryingPendingSave = false
    @Published public private(set) var isClosingCapture = false
    private var closingCaptureGeneration: Int?
    private var audioOwnershipUnproven = false
    private var recordingURL: URL?
    private var pendingUploads: [String: PendingUpload] = [:]
    private var pendingUploadOperationGenerations: [String: Int] = [:]
    private var deliveryOperationGeneration = 0
    private var annotationDraftSessionID: String?
    private var elapsedTickerTask: Task<Void, Never>?
    private var recordingStartedAt: Date?
    private var activeSegmentStartedAt: Date?
    private var accumulatedActiveSeconds: TimeInterval = 0
    private var appliedSpokenCommandTranscriptIDs: Set<String> = []
    private var recoveredRecorder: (any ScarecrowiOSLiveAudioRecording)?
    /// Immutable, capture-local facts. Draft fields remain editable UI state;
    /// only accepted events ever enter the canonical sidecar.
    private var acceptedCaptureEvents: [ScarecrowSessionEvent] = []
    private var acceptedAnnotationValues: [ScarecrowAnnotationAction: String] = [:]
    private var acceptedTitle: String?
    private var acceptedDetails: String?
    private var acceptedTranscriptTexts: [String: String] = [:]
    private var nextCaptureCommitSequence: Int64 = 0
    private var captureGeneration = 0
    private var frozenCaptureGeneration: Int?
    private var activeAnnotationEditor: ScarecrowAnnotationAction?
    @Published public var annotationEditorDraft: String = ""

    private struct PendingUpload {
        let sessionID: String
        let createdAt: Date
        let audioURL: URL
        let manifestURL: URL
        let byteCount: Int64
        let audioSHA256: String
    }

    private func beginCaptureEvents() {
        captureGeneration += 1
        frozenCaptureGeneration = nil
        acceptedCaptureEvents = []
        acceptedAnnotationValues = [:]
        acceptedTitle = nil
        acceptedDetails = nil
        acceptedTranscriptTexts = [:]
        nextCaptureCommitSequence = 0
        activeAnnotationEditor = nil
        annotationEditorDraft = ""
    }

    public init(
        account: any ScarecrowiOSAccountProviding,
        microphone: any ScarecrowiOSMicrophoneProviding,
        recorderFactory: any ScarecrowiOSAudioRecorderProviding,
        uploader: any ScarecrowiOSUploadProviding,
        backgroundTasks: (any ScarecrowBackgroundTasking)? = nil,
        fileDirectory: URL = ScarecrowiOSViewModel.activeCaptureDirectory,
        sessionIDProvider: @escaping () -> String = { UUID().uuidString.lowercased() },
        dateProvider: @escaping () -> Date = Date.init,
        recoveredRecorderProvider: @escaping (URL) throws -> any ScarecrowiOSLiveAudioRecording = { url in
            guard let recorder = try ScarecrowSpeechEngine.recoverIncompleteCapture(at: url, action: .resume) else {
                throw CocoaError(.fileNoSuchFile)
            }
            return recorder
        }
    ) {
        self.account = account
        self.microphone = microphone
        self.recorderFactory = recorderFactory
        self.uploader = uploader
        self.backgroundTasks = backgroundTasks ?? ScarecrowNoBackgroundTasks()
        self.fileDirectory = fileDirectory
        self.sessionIDProvider = sessionIDProvider
        self.dateProvider = dateProvider
        self.recoveredRecorderProvider = recoveredRecorderProvider
    }

    public var isReadyToRecord: Bool {
        microphoneState == .authorized && captureState == .idle && !audioOwnershipUnproven && closingCaptureGeneration == nil && incompleteCaptureForRecovery == nil
            && !enrollment.intents.values.contains { $0.stage == .closing }
    }

    public var hasIncompleteCaptureForRecovery: Bool {
        incompleteCaptureForRecovery != nil
    }

    public func refreshPreflight() async {
        accountState = .checking
        accountState = await account.accountState()
        microphoneState = microphone.currentState()
        do {
            try await uploader.prepare()
            await refreshRecordings()
        } catch {
            showDeliveryFailure(
                "Pending uploads could not be restored: \(error.localizedDescription)",
                sessionID: nil,
                retry: true)
            return
        }
        schedulePendingDelivery()
        if captureState == .failure(message: errorMessage ?? "") {
            captureState = .idle
        }
    }

    public func requestMicrophoneAccess() async {
        microphoneState = await microphone.requestAccess()
        if microphoneState == .denied {
            showCaptureFailure("Microphone access is denied. Enable it in Settings, then try again.", retry: false)
        } else if captureState == .failure(message: errorMessage ?? "") {
            clearFailure()
        }
    }

    public func refreshRecordings() async {
        recordingCatalogState = .loading
        do {
            if let libraryRecords = try await uploader.recordingLibraryRecords() {
                recordings = libraryRecords.map(ScarecrowRecordingCatalogItem.init(record:))
                    .sorted { $0.createdAt > $1.createdAt }
            } else {
                recordings = try await uploader.recordingPackages()
                    .map(ScarecrowRecordingCatalogItem.init(record:))
                    .sorted { $0.createdAt > $1.createdAt }
            }
            recordingCatalogState = .available
        } catch {
            recordings = []
            recordingCatalogState = .unavailable("Recordings could not be loaded. Try again.")
        }
    }

    /// Scans the durable Application Support capture root during launch. The
    /// speech engine performs the marker-aware scan; this model retains the
    /// returned engine until the recovery decision is made in the UI.
    public func discoverIncompleteCaptureAtLaunch() {
        guard incompleteCaptureForRecovery == nil else { return }
        do {
            try enrollment.restore()
            pendingSaveCount = enrollment.pendingSaves.count
            guard let captureURL = try incompleteCaptureURL() else {
                return
            }
            let recorder = try recoveredRecorderProvider(captureURL)
            recoveredRecorder = recorder
            incompleteCaptureForRecovery = captureURL
        } catch {
            audioOwnershipUnproven = true
            showCaptureFailure("Could not inspect an interrupted recording: \(error.localizedDescription)", retry: false)
        }
    }

    /// Applies the decision presented for a capture found at launch. A resumed
    /// capture remains in staging until its normal Stop has durably closed the
    /// complete WAV; finalized captures are enrolled immediately.
    public func recoverIncompleteCapture(_ action: ScarecrowSpeechRecoveryAction) async {
        guard let captureURL = incompleteCaptureForRecovery else { return }
        do {
            switch action {
            case .resume:
                guard let recoveredRecorder else {
                    throw CocoaError(.fileNoSuchFile)
                }
                try recoveredRecorder.start()
                recorder = recoveredRecorder
                recordingURL = captureURL
                let startedAt = recoveredCaptureCreatedAt(at: captureURL)
                recordingStartedAt = startedAt
                activeSegmentStartedAt = dateProvider()
                accumulatedActiveSeconds = 0
                elapsedSeconds = 0
                errorMessage = nil
                canRetry = false
                isRecordingPaused = false
                liveTranscripts = []
                lastSpokenCommandConfirmation = nil
                appliedSpokenCommandTranscriptIDs = []
                beginCaptureEvents()
                let recoveredID = captureURL.deletingPathExtension().lastPathComponent
                    .replacingOccurrences(of: "scarecrow-", with: "", options: .anchored)
                if let original = enrollment.intents[recoveredID] {
                    acceptedCaptureEvents = original.eventsAsset.events.filter { $0.kind != .lifecycle }
                    acceptedTitle = original.displayTitle
                    acceptedDetails = original.details
                    nextCaptureCommitSequence = acceptedCaptureEvents.map { commitSequence(of: $0) }.max() ?? 0
                }
                audioOwnershipUnproven = false
                captureState = .recording
                scheduleElapsedTicker()
                observeSpeechEngine(recoveredRecorder)
            case .finalize:
                _ = try ScarecrowSpeechEngine.recoverIncompleteCapture(at: captureURL, action: .finalize)
                try await enrollRecoveredCapture(at: captureURL)
            case .discard:
                try enrollment.discard(captureURL)
                audioOwnershipUnproven = false
                captureState = .idle
                errorMessage = nil
                canRetry = false
                pendingSaveCount = enrollment.pendingSaves.count
                if pendingSaveCount == 0 { pendingSaveError = nil }
            }
            incompleteCaptureForRecovery = nil
            recoveredRecorder = nil
            await refreshRecordings()
        } catch {
            showCaptureFailure("Could not recover the interrupted recording: \(error.localizedDescription)", retry: false)
        }
    }

    private func incompleteCaptureURL() throws -> URL? {
        try FileManager.default.contentsOfDirectory(
            at: fileDirectory,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        )
        .filter {
            $0.pathExtension == "incomplete"
                && $0.deletingPathExtension().pathExtension.lowercased() == "wav"
        }
        .filter { marker in
            !enrollment.pendingSaves.contains { $0.audioURL == marker.deletingPathExtension() }
        }
        .sorted { $0.lastPathComponent < $1.lastPathComponent }
        .first?
        .deletingPathExtension()
    }

    private func enrollRecoveredCapture(at captureURL: URL) async throws {
        let sessionID = captureURL.deletingPathExtension().lastPathComponent
            .replacingOccurrences(of: "scarecrow-", with: "", options: .anchored)
        let createdAt = recoveredCaptureCreatedAt(at: captureURL)
        let original = enrollment.intents[sessionID] ?? .init(
            sessionID: sessionID, createdAt: createdAt, audioURL: captureURL,
            stage: .closing, eventsAsset: .init(events: [
                .lifecycle(event: "recording_started", timestamp: createdAt)]),
            displayTitle: nil, details: nil, audioProvenClosed: false,
            speechFinalized: false, speechFailure: nil)
        var events = original.eventsAsset.events
        events.append(.lifecycle(event: "recording_stopped", timestamp: dateProvider()))
        let recoveredOutcome = ScarecrowSpeechCloseOutcome(
            microphone: .stopped, audio: .durablyClosed,
            speech: .incomplete(reason: "Recovered audio has no speech finalization proof."))
        do {
            let finalized = try enrollment.finalize(original, outcome: recoveredOutcome, eventsAsset: .init(events: events))
            try await saveCapture(finalized)
        } catch {
            showPendingSaveFailure(error)
            // Audio is closed, so failed enrollment remains a retryable save.
            if pendingSaveCount == 0 { throw error }
        }
        audioOwnershipUnproven = false
        captureState = .idle
    }

    private func recoveredCaptureCreatedAt(at captureURL: URL) -> Date {
        let attributes = try? FileManager.default.attributesOfItem(atPath: captureURL.path)
        return attributes?[.creationDate] as? Date ?? dateProvider()
    }

    public func startRecording() {
        guard microphoneState == .authorized else {
            showCaptureFailure("Microphone access is required. Use Allow Microphone, then try again.", retry: false)
            return
        }
        guard isReadyToRecord else { return }

        do {
            try FileManager.default.createDirectory(at: fileDirectory, withIntermediateDirectories: true)
            let sessionID = sessionIDProvider()
            let url = fileDirectory.appendingPathComponent("scarecrow-\(sessionID).wav")
            let newRecorder = try recorderFactory.makeRecorder(at: url)
            try newRecorder.start()
            recorder = newRecorder
            recordingURL = url
            let startedAt = dateProvider()
            recordingStartedAt = startedAt
            activeSegmentStartedAt = startedAt
            accumulatedActiveSeconds = 0
            elapsedSeconds = 0
            errorMessage = nil
            canRetry = false
            isRecordingPaused = false
            liveTranscripts = []
            lastSpokenCommandConfirmation = nil
            appliedSpokenCommandTranscriptIDs = []
            beginCaptureEvents()
            annotationDraftSessionID = sessionID
            invalidateDeliveryPresentation()
            captureState = .recording
            scheduleElapsedTicker()
            if let castRecorder = newRecorder as? any ScarecrowiOSLiveAudioRecording {
                observeSpeechEngine(castRecorder)
            }
        } catch {
            showCaptureFailure("Could not start recording: \(error.localizedDescription)", retry: false)
        }
    }

    public func pauseRecording() {
        guard captureState == .recording,
              !isRecordingPaused,
              let recorder = recorder as? any ScarecrowiOSLiveAudioRecording else { return }
        recorder.pause()
        accumulatedActiveSeconds = activeElapsedSeconds(at: dateProvider())
        activeSegmentStartedAt = nil
        elapsedSeconds = accumulatedActiveSeconds
        isRecordingPaused = true
        elapsedTickerTask?.cancel()
    }

    public func resumeRecording() {
        guard captureState == .recording,
              isRecordingPaused,
              let recorder = recorder as? any ScarecrowiOSLiveAudioRecording else { return }
        do {
            try recorder.resume()
            activeSegmentStartedAt = dateProvider()
            isRecordingPaused = false
            scheduleElapsedTicker()
        } catch {
            showCaptureFailure("Could not resume recording: \(error.localizedDescription)", retry: false)
        }
    }

    private func observeSpeechEngine(_ recorder: any ScarecrowiOSLiveAudioRecording) {
        let generation = captureGeneration
        recorder.onTranscripts = { [weak self] transcripts in
            DispatchQueue.main.async {
                self?.receiveTranscripts(transcripts, generation: generation)
            }
        }
        recorder.onPeak = { [weak self] peak in
            DispatchQueue.main.async {
                self?.audioLevelMeter = peak
            }
        }
    }

    public var liveTranscriptDisplayText: String {
        liveTranscripts
            .filter { transcript in
                let isCompleteCommand = ScarecrowSpokenAnnotationCommand.parse(transcript.text) != nil
                let isVolatileCommandPrefix = !transcript.isFinal &&
                    ScarecrowSpokenAnnotationCommand.isCommandOrPrefix(transcript.text)
                return !isCompleteCommand && !isVolatileCommandPrefix
            }
            .map(\.text)
            .joined(separator: " ")
    }

    /// Applies commands only after Speech marks an utterance final. Speaker
    /// hints and tasks append as lines; context, note, and title replace their
    /// draft. A finalized time range is applied at most once.
    public func receiveTranscripts(_ transcripts: [ScarecrowSpeechTranscript]) {
        receiveTranscripts(transcripts, generation: captureGeneration)
    }

    private func receiveTranscripts(
        _ transcripts: [ScarecrowSpeechTranscript],
        generation: Int,
        allowingFrozenCapture: Bool = false
    ) {
        guard generation == captureGeneration,
              allowingFrozenCapture || frozenCaptureGeneration != generation else { return }
        liveTranscripts = transcripts
        for transcript in transcripts where transcript.isFinal {
            acceptFinalTranscript(transcript)
            guard !appliedSpokenCommandTranscriptIDs.contains(transcript.id),
                  let command = ScarecrowSpokenAnnotationCommand.parse(transcript.text) else { continue }
            appliedSpokenCommandTranscriptIDs.insert(transcript.id)
            acceptSpokenCommand(command)
            lastSpokenCommandConfirmation = "Captured \(command.name.confirmationName)"
        }
    }

    private func acceptFinalTranscript(_ transcript: ScarecrowSpeechTranscript) {
        let start = Int64((transcript.startSeconds * 1_000).rounded())
        let end = Int64((transcript.endSeconds * 1_000).rounded())
        guard end >= start else { return }
        let rangeKey = "\(start):\(end)"
        guard acceptedTranscriptTexts[rangeKey] != transcript.text else { return }
        acceptedTranscriptTexts[rangeKey] = transcript.text
        nextCaptureCommitSequence += 1
        acceptedCaptureEvents.append(.transcriptSegment(
            text: transcript.text,
            rangeStartMilliseconds: start,
            rangeEndMilliseconds: end,
            captureOffsetMilliseconds: start,
            commitSequence: nextCaptureCommitSequence,
            timestamp: dateProvider()))
    }

    private func acceptSpokenCommand(_ command: ScarecrowSpokenAnnotationCommand) {
        switch command.name {
        case .speakers:
            appendAnnotationLine(command.value, to: &annotationSpeakerHints)
            acceptAnnotationValue(annotationSpeakerHints, action: .speaker)
        case .context:
            annotationContext = command.value
            acceptAnnotationValue(command.value, action: .context)
        case .task:
            appendAnnotationLine(command.value, to: &annotationTasks)
            acceptAnnotationValue(annotationTasks, action: .task)
        case .note:
            annotationNotes = command.value
            acceptAnnotationValue(command.value, action: .note)
        case .title:
            recordingName = command.value
            acceptedTitle = command.value
            acceptedCaptureEvents.append(.context(
                text: command.value, key: "recording_name", timestamp: dateProvider()))
        }
    }

    /// Opens a separate editor draft. A dismissed sheet never changes the
    /// capture event log; Done and terminal Stop are the only editor commits.
    public func beginAnnotationEditor(_ action: ScarecrowAnnotationAction) {
        activeAnnotationEditor = action
        annotationEditorDraft = annotationValue(for: action)
    }

    public func commitAnnotationEditor(_ action: ScarecrowAnnotationAction) {
        guard activeAnnotationEditor == action else { return }
        setAnnotationValue(annotationEditorDraft, for: action)
        acceptAnnotationValue(annotationEditorDraft, action: action)
        activeAnnotationEditor = nil
    }

    public func discardAnnotationEditor(_ action: ScarecrowAnnotationAction) {
        guard activeAnnotationEditor == action else { return }
        activeAnnotationEditor = nil
        annotationEditorDraft = ""
    }

    public func discardAnnotationEditor() {
        guard activeAnnotationEditor != nil else { return }
        activeAnnotationEditor = nil
        annotationEditorDraft = ""
    }

    private func annotationValue(for action: ScarecrowAnnotationAction) -> String {
        switch action {
        case .speaker: return annotationSpeakerHints
        case .context: return annotationContext
        case .task: return annotationTasks
        case .note: return annotationNotes
        }
    }

    private func setAnnotationValue(_ value: String, for action: ScarecrowAnnotationAction) {
        switch action {
        case .speaker: annotationSpeakerHints = value
        case .context: annotationContext = value
        case .task: annotationTasks = value
        case .note: annotationNotes = value
        }
    }

    private func acceptAnnotationValue(_ value: String, action: ScarecrowAnnotationAction) {
        let normalized = value.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !normalized.isEmpty, acceptedAnnotationValues[action] != normalized else { return }
        acceptedAnnotationValues[action] = normalized
        switch action {
        case .speaker:
            for (index, name) in nonemptyLines(normalized).enumerated() {
                acceptedCaptureEvents.append(.speakerHint(
                    label: "SPEAKER_\(String(format: "%02d", index))", name: name, timestamp: dateProvider()))
            }
        case .context:
            acceptedCaptureEvents.append(.context(text: normalized, timestamp: dateProvider()))
        case .task:
            for task in nonemptyLines(normalized) {
                acceptedCaptureEvents.append(.task(text: task, timestamp: dateProvider()))
            }
        case .note:
            acceptedDetails = normalized
            acceptedCaptureEvents.append(.note(text: normalized, timestamp: dateProvider()))
        }
    }

    private func commitOpenAnnotationDrafts() {
        if let activeAnnotationEditor {
            commitAnnotationEditor(activeAnnotationEditor)
        }
        let title = recordingName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !title.isEmpty, acceptedTitle != title {
            acceptedTitle = title
            acceptedCaptureEvents.append(.context(
                text: title, key: "recording_name", timestamp: dateProvider()))
        }
        for action in [.note, .context, .task, .speaker] as [ScarecrowAnnotationAction] {
            acceptAnnotationValue(annotationValue(for: action), action: action)
        }
    }

    private func appendAnnotationLine(_ value: String, to draft: inout String) {
        draft = draft.isEmpty ? value : "\(draft)\n\(value)"
    }

    public func stopRecordingAndUpload() async {
        guard captureState == .recording, closingCaptureGeneration == nil,
              let recorder, let recordingURL, let startedAt = recordingStartedAt else { return }
        let generation = captureGeneration
        closingCaptureGeneration = generation
        isClosingCapture = true
        frozenCaptureGeneration = generation
        defer {
            if closingCaptureGeneration == generation { closingCaptureGeneration = nil; isClosingCapture = false }
        }
        elapsedTickerTask?.cancel()
        elapsedTickerTask = nil
        commitOpenAnnotationDrafts()
        let sessionID = recordingURL.deletingPathExtension().lastPathComponent
            .replacingOccurrences(of: "scarecrow-", with: "", options: .anchored)
        let intent = ScarecrowCaptureEnrollmentIntent(
            sessionID: sessionID, createdAt: startedAt, audioURL: recordingURL,
            stage: .closing, eventsAsset: .init(events: [
                .lifecycle(event: "recording_started", timestamp: startedAt)] + acceptedCaptureEvents),
            displayTitle: acceptedTitle, details: acceptedDetails,
            audioProvenClosed: false, speechFinalized: false, speechFailure: nil)
        // A failed intent write must never prevent microphone shutdown. The
        // worker retains its original marker until enrollment succeeds.
        try? enrollment.persist(intent)
        let closeOutcome = await recorder.close()
        // Admission cannot replace this capture while closingGeneration is
        // reserved. A stale completion must never clear a newer recorder.
        guard generation == captureGeneration else { return }
        self.recorder = nil
        recordingStartedAt = nil
        isRecordingPaused = false
        guard closeOutcome.isAudioProvenClosed else {
            audioOwnershipUnproven = true
            showCaptureFailure("Recording closure could not be verified. Recover the recording before starting another.", retry: false)
            discoverIncompleteCaptureAtLaunch()
            return
        }
        if let transcripts = closeOutcome.transcripts {
            receiveTranscripts(transcripts, generation: generation, allowingFrozenCapture: true)
        }
        let stoppedAt = dateProvider()
        elapsedSeconds = activeElapsedSeconds(at: stoppedAt)
        accumulatedActiveSeconds = elapsedSeconds
        activeSegmentStartedAt = nil
        let events = makeEventsAsset(startedAt: startedAt, stoppedAt: stoppedAt, closeOutcome: closeOutcome)
        // The immutable snapshot is complete. Release capture admission before
        // awaiting storage, so a pending save cannot own the next microphone.
        self.recordingURL = nil
        closingCaptureGeneration = nil
        isClosingCapture = false
        captureState = .idle
        do {
            let finalized = try enrollment.finalize(intent, outcome: closeOutcome, eventsAsset: events)
            pendingSaveCount = enrollment.pendingSaves.count
            try await saveCapture(finalized)
        } catch {
            showPendingSaveFailure(error)
        }
    }

    private func showPendingSaveFailure(_ error: Error) {
        pendingSaveCount = enrollment.pendingSaves.count
        pendingSaveError = "Recording could not be saved: \(error.localizedDescription)"
    }

    public func retryPendingSaves() async {
        guard !isRetryingPendingSave else { return }
        isRetryingPendingSave = true
        defer { isRetryingPendingSave = false; pendingSaveCount = enrollment.pendingSaves.count }
        for intent in enrollment.pendingSaves {
            do { try await saveCapture(intent) } catch { showPendingSaveFailure(error) }
        }
    }

    private func saveCapture(_ intent: ScarecrowCaptureEnrollmentIntent) async throws {
        let presentationGeneration = captureGeneration
        var pendingDelivery: PendingUpload?
        let enrolled = try await enrollment.enroll(intent, uploader: uploader) {
            guard intent.speechFinalized else { return }
            // Package before retiring the exact intent. A source/read failure
            // remains a pending save that Retry can repair without microphone IO.
            let sourceURL: URL
            if self.uploader.canReleaseCaptureStaging {
                sourceURL = try await self.uploader.recordingAssetURL(sessionID: intent.sessionID)
            } else {
                sourceURL = intent.audioURL
            }
            let data = try Data(contentsOf: sourceURL, options: .mappedIfSafe)
            let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            pendingDelivery = .init(sessionID: intent.sessionID, createdAt: intent.createdAt,
                audioURL: sourceURL,
                manifestURL: intent.audioURL.deletingPathExtension().appendingPathExtension("json"),
                byteCount: Int64(data.count), audioSHA256: digest)
        }
        guard enrolled else { return }
        pendingSaveCount = enrollment.pendingSaves.count
        if pendingSaveCount == 0 { pendingSaveError = nil }
        await refreshRecordings()
        guard intent.speechFinalized else {
            if captureGeneration == presentationGeneration, captureState != .recording {
                showDeliveryFailure(
                    "Recording audio was saved locally, but transcription is incomplete: \(intent.speechFailure ?? "Speech finalization was not proven.")",
                    sessionID: intent.sessionID, retry: false)
            }
            return
        }
        if let pendingDelivery { enqueueDelivery(pendingDelivery) }
    }

    public func retryUpload() async {
        if case let .failure(sessionID?, _) = deliveryState,
           let pendingUpload = cachedRetry(for: sessionID) {
            enqueueDelivery(pendingUpload)
            return
        }

        await refreshRecordings()
        guard let failed = recordings.first(where: {
            $0.state == .failed && $0.enabledActions.contains(.retryToMac)
        }) else {
            showDeliveryFailure(Self.notRetryableMessage, sessionID: nil, retry: false)
            return
        }
        await retryPersistedUpload(sessionID: failed.sessionID)
    }

    /// Retries a specific failed catalog row after a relaunch.
    public func retryUpload(sessionID: String) async {
        if let pendingUpload = cachedRetry(for: sessionID) {
            enqueueDelivery(pendingUpload)
            return
        }
        await refreshRecordings()
        guard recordings.contains(where: {
            $0.sessionID == sessionID &&
                ($0.enabledActions.contains(.retryToMac) || $0.enabledActions.contains(.sendToMac))
        }) else {
            showDeliveryFailure(Self.notRetryableMessage, sessionID: sessionID, retry: false)
            return
        }
        await retryPersistedUpload(sessionID: sessionID)
    }

    /// The in-memory retry for a capture, unless its row has since been
    /// delivered or rejected. A stale entry is dropped so the caller falls
    /// back to the row's own eligibility.
    private func cachedRetry(for sessionID: String) -> PendingUpload? {
        guard let pending = pendingUploads[sessionID] else { return nil }
        if let row = recordings.first(where: { $0.sessionID == sessionID }),
           !row.enabledActions.contains(.retryToMac), !row.enabledActions.contains(.sendToMac) {
            pendingUploads[sessionID] = nil
            return nil
        }
        return pending
    }

    static let notRetryableMessage =
        "This recording can't be sent to the Mac. It stays on this iPhone, and Share Audio still works."

    /// Number of recordings a "Retry all" would attempt.
    public var pendingDeliveryCount: Int {
        ScarecrowPendingDelivery.eligibleSessionIDs(in: recordings).count
    }

    /// Starts one unprompted drain unless one is already running. Runs after
    /// `prepare()` at launch and whenever the scene becomes active.
    public func schedulePendingDelivery() {
        guard pendingDeliveryTask == nil else { return }
        pendingDeliveryTask = Task { [weak self] in
            await self?.deliverPending(presentingFailures: false)
            self?.pendingDeliveryTask = nil
        }
    }

    func waitForScheduledPendingDelivery() async {
        await pendingDeliveryTask?.value
    }

    /// The user-initiated drain behind "Retry all". Failures are shown.
    public func retryAllPending() async {
        await deliverPending(presentingFailures: true)
    }

    /// Sends eligible library rows one at a time, oldest first. An unprompted
    /// run needs a paired Mac and stays quiet: rows carry the outcome, and no
    /// failure card appears just because the Mac is not nearby.
    private func deliverPending(presentingFailures: Bool) async {
        guard !isDeliveringPending, isIdleForPendingDelivery,
              presentingFailures || uploader.canAttemptAutomaticDelivery else { return }
        isDeliveringPending = true
        defer { isDeliveringPending = false }
        await refreshRecordings()
        var lastFailure: (sessionID: String, error: Error)?
        for sessionID in ScarecrowPendingDelivery.eligibleSessionIDs(in: recordings) {
            guard isIdleForPendingDelivery else { break }
            do {
                _ = try await backgroundTasks.runDelivery(named: "Scarecrow delivery") { [uploader] in
                    try await uploader.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in })
                }
                await refreshRecordings()
                reconcileDrainedDelivery(sessionID: sessionID, error: nil)
            } catch {
                lastFailure = (sessionID, error)
                await refreshRecordings()
                reconcileDrainedDelivery(sessionID: sessionID, error: error)
                if ScarecrowPendingDelivery.stopsDrain(after: error) { break }
            }
        }
        if presentingFailures, let lastFailure, isIdleForPendingDelivery {
            showDeliveryFailure(
                "Upload failed: \(lastFailure.error.localizedDescription)",
                sessionID: lastFailure.sessionID,
                retry: Self.isRetryable(lastFailure.error))
        }
    }

    /// A drained row that was delivered or rejected must not keep an older
    /// failure card's Try again, or a cached retry, pointing at it.
    private func reconcileDrainedDelivery(sessionID: String, error: Error?) {
        if let error, Self.isRetryable(error) { return }
        pendingUploads[sessionID] = nil
        guard case .failure(let failedSessionID?, _) = deliveryState, failedSessionID == sessionID else { return }
        if error == nil {
            errorMessage = nil
            canRetry = false
            deliveryState = .success(sessionID: sessionID)
        } else {
            showDeliveryFailure(Self.notRetryableMessage, sessionID: sessionID, retry: false)
        }
    }

    /// A drain never competes with a capture or a presented delivery.
    private var isIdleForPendingDelivery: Bool {
        guard captureState != .recording, !isRecordingPaused, closingCaptureGeneration == nil else { return false }
        if case .uploading = deliveryState { return false }
        return true
    }

    private static func isRetryable(_ error: Error) -> Bool {
        ScarecrowOutbox.failureDisposition(for: error) != .contentInvalid
    }

    private func retryPersistedUpload(sessionID: String) async {
        if case .uploading(let activeSessionID) = deliveryState, activeSessionID == sessionID { return }
        let operationGeneration = beginDeliveryOperation(sessionID: sessionID)
        errorMessage = nil
        canRetry = false
        do {
            let result = try await backgroundTasks.runDelivery(named: "Scarecrow delivery") { [uploader] in
                try await uploader.retryPersistedUpload(
                    sessionID: sessionID,
                    onProgress: { [weak self] update in
                        Task { @MainActor in
                            guard self?.isCurrentDeliveryOperation(operationGeneration) == true else { return }
                            self?.progress = update
                        }
                    })
            }
            guard let result else {
                guard isCurrentDeliveryOperation(operationGeneration) else { return }
                showDeliveryFailure("This recording is no longer available to retry.", sessionID: sessionID, retry: false)
                return
            }
            guard isCurrentDeliveryOperation(operationGeneration) else { return }
            deliveryState = .success(sessionID: result.sessionID)
            await refreshRecordings()
        } catch ScarecrowOutboxError.duplicatePublication(_) {
            guard isCurrentDeliveryOperation(operationGeneration) else { return }
            // Another owner holds this lease. Release only this presentation,
            // allowing a later explicit retry without reporting a send failure.
            invalidateDeliveryPresentation()
            canRetry = true
            await refreshRecordings()
        } catch {
            guard isCurrentDeliveryOperation(operationGeneration) else { return }
            showDeliveryFailure(
                "Upload failed: \(error.localizedDescription)",
                sessionID: sessionID,
                retry: Self.isRetryable(error))
            await refreshRecordings()
        }
    }

    /// Throws when the save is refused, so the editor can keep the draft and show the error.
    public func renameRecording(sessionID: String, title: String?) async throws {
        try await uploader.renameRecording(sessionID: sessionID, title: title)
        await refreshRecordings()
    }

    /// Throws when the save is refused, so the editor can keep the draft and show the error.
    public func editRecordingDetails(sessionID: String, details: String?) async throws {
        try await uploader.editRecordingDetails(sessionID: sessionID, details: details)
        await refreshRecordings()
    }

    public func recordingAssetURL(sessionID: String) async throws -> URL {
        try await uploader.recordingAssetURL(sessionID: sessionID)
    }

    public func shareableRecordingAssetURL(sessionID: String) async throws -> URL {
        try await uploader.shareableRecordingAssetURL(sessionID: sessionID)
    }

    private func scheduleElapsedTicker() {
        elapsedTickerTask?.cancel()
        elapsedTickerTask = Task { [weak self] in
            do {
                while !Task.isCancelled {
                    try await Task.sleep(for: .milliseconds(100))
                    guard !Task.isCancelled else { return }
                    await self?.updateElapsedTime()
                }
            } catch {
                return
            }
        }
    }

    private func updateElapsedTime() {
        guard captureState == .recording else { return }
        elapsedSeconds = activeElapsedSeconds(at: dateProvider())
    }

    private func activeElapsedSeconds(at date: Date) -> TimeInterval {
        guard let activeSegmentStartedAt else { return accumulatedActiveSeconds }
        return accumulatedActiveSeconds + max(0, date.timeIntervalSince(activeSegmentStartedAt))
    }

    private func enqueueDelivery(_ pending: PendingUpload) {
        if case .uploading(let activeSessionID) = deliveryState, activeSessionID == pending.sessionID { return }
        let operationGeneration = beginDeliveryOperation(sessionID: pending.sessionID)
        pendingUploads[pending.sessionID] = pending
        pendingUploadOperationGenerations[pending.sessionID] = operationGeneration
        errorMessage = nil
        canRetry = false
        Task { [weak self] in
            await self?.upload(pending, operationGeneration: operationGeneration)
        }
    }

    private func beginDeliveryOperation(sessionID: String) -> Int {
        deliveryOperationGeneration += 1
        deliveryState = .uploading(sessionID: sessionID)
        return deliveryOperationGeneration
    }

    private func invalidateDeliveryPresentation() {
        deliveryOperationGeneration += 1
        if case .uploading = deliveryState {
            deliveryState = .idle
            progress = nil
            errorMessage = nil
            canRetry = false
        }
    }

    private func isCurrentDeliveryOperation(_ generation: Int) -> Bool {
        generation == deliveryOperationGeneration
    }

    private func upload(_ pending: PendingUpload, operationGeneration: Int) async {
        let progressStream = AsyncStream.makeStream(of: ScarecrowProgress.self)
        let progressConsumer = Task { @MainActor [weak self] in
            for await update in progressStream.stream {
                guard self?.isCurrentDeliveryOperation(operationGeneration) == true else { continue }
                self?.progress = update
            }
        }
        do {
            let result = try await backgroundTasks.runDelivery(named: "Scarecrow delivery") { [uploader] in
                try await uploader.upload(
                    sessionID: pending.sessionID,
                    createdAt: pending.createdAt,
                    audioURL: pending.audioURL,
                    manifestURL: pending.manifestURL,
                    byteCount: pending.byteCount,
                    audioSHA256: pending.audioSHA256,
                    onProgress: { update in
                        progressStream.continuation.yield(update)
                    })
            }
            progressStream.continuation.finish()
            await progressConsumer.value
            if pendingUploadOperationGenerations[pending.sessionID] == operationGeneration {
                pendingUploads[pending.sessionID] = nil
                pendingUploadOperationGenerations[pending.sessionID] = nil
            }
            guard isCurrentDeliveryOperation(operationGeneration) else {
                await refreshRecordings()
                return
            }
            if progress?.phase != .complete {
                progress = .init(phase: .complete, message: "Delivery complete", fraction: 1)
            }
            deliveryState = .success(sessionID: result.sessionID)
            if annotationDraftSessionID == pending.sessionID {
                clearAnnotationDrafts()
            }
            await refreshRecordings()
        } catch ScarecrowOutboxError.duplicatePublication(_) {
            progressStream.continuation.finish()
            await progressConsumer.value
            guard isCurrentDeliveryOperation(operationGeneration) else { return }
            invalidateDeliveryPresentation()
            canRetry = true
            await refreshRecordings()
        } catch {
            progressStream.continuation.finish()
            await progressConsumer.value
            let retryable = Self.isRetryable(error)
            if !retryable, pendingUploadOperationGenerations[pending.sessionID] == operationGeneration {
                // A Mac rejection is terminal; "Try again" must not resend it.
                pendingUploads[pending.sessionID] = nil
                pendingUploadOperationGenerations[pending.sessionID] = nil
            }
            guard isCurrentDeliveryOperation(operationGeneration) else {
                await refreshRecordings()
                return
            }
            showDeliveryFailure(
                "Upload failed: \(error.localizedDescription)",
                sessionID: pending.sessionID,
                retry: retryable)
            await refreshRecordings()
        }
    }

    private func makeEventsAsset(
        startedAt: Date,
        stoppedAt: Date,
        closeOutcome: ScarecrowSpeechCloseOutcome
    ) -> ScarecrowEventsAsset {
        var events: [ScarecrowSessionEvent] = [
            .lifecycle(event: "recording_started", timestamp: startedAt),
        ]
        events.append(contentsOf: materializedTranscriptEvents())
        events.append(contentsOf: acceptedCaptureEvents.filter { $0.kind != .transcriptSegment })
        events.append(contentsOf: transcriptCoverageGapEvents(closeOutcome, timestamp: stoppedAt))
        events.append(.lifecycle(event: "recording_stopped", timestamp: stoppedAt))
        return ScarecrowEventsAsset(events: events)
    }

    private func materializedTranscriptEvents() -> [ScarecrowSessionEvent] {
        acceptedCaptureEvents
            .filter { $0.kind == .transcriptSegment }
            .sorted { commitSequence(of: $0) < commitSequence(of: $1) }
            .reduce(into: [ScarecrowSessionEvent]()) { materialized, event in
                guard let range = transcriptRange(of: event) else { return }
                materialized.removeAll { prior in
                    guard let priorRange = transcriptRange(of: prior) else { return false }
                    return priorRange.lowerBound < range.upperBound && range.lowerBound < priorRange.upperBound
                }
                materialized.append(event)
            }
            .sorted {
                let left = transcriptRange(of: $0)?.lowerBound ?? 0
                let right = transcriptRange(of: $1)?.lowerBound ?? 0
                return left == right ? commitSequence(of: $0) < commitSequence(of: $1) : left < right
            }
    }

    private func transcriptRange(of event: ScarecrowSessionEvent) -> Range<Int64>? {
        guard let metadata = event.metadata,
              let start = metadata[ScarecrowEventMetadataKey.rangeStartMilliseconds].flatMap(Int64.init),
              let end = metadata[ScarecrowEventMetadataKey.rangeEndMilliseconds].flatMap(Int64.init),
              end >= start else { return nil }
        return start..<end
    }

    private func commitSequence(of event: ScarecrowSessionEvent) -> Int64 {
        event.metadata?[ScarecrowEventMetadataKey.commitSequence].flatMap(Int64.init) ?? 0
    }

    private func transcriptCoverageGapEvents(
        _ outcome: ScarecrowSpeechCloseOutcome,
        timestamp: Date
    ) -> [ScarecrowSessionEvent] {
        guard let coverage = outcome.audioCoverage else { return [] }
        let base = max(0, outcome.preResumeCaptureOffsetSeconds ?? 0)
        let covered = coverage.coveredAudioRange
        let totalEnd = max(base, covered?.endSeconds ?? 0, coverage.uncoveredAudioRange?.endSeconds ?? 0)
        guard totalEnd > 0 else { return [] }
        let coveredStart = max(0, covered?.startSeconds ?? totalEnd)
        let coveredEnd = min(totalEnd, max(coveredStart, covered?.endSeconds ?? coveredStart))
        let gaps: [ScarecrowSpeechAudioRange]
        if covered != nil {
            gaps = [
                coveredStart > 0 ? .init(startSeconds: 0, endSeconds: coveredStart) : nil,
                coveredEnd < totalEnd ? .init(startSeconds: coveredEnd, endSeconds: totalEnd) : nil,
            ].compactMap { $0 }
        } else {
            gaps = [.init(startSeconds: 0, endSeconds: totalEnd)]
        }
        return gaps.filter { $0.endSeconds > $0.startSeconds }.map { gap in
            .lifecycle(
                event: "transcript_coverage_gap",
                metadata: [
                    ScarecrowEventMetadataKey.rangeStartMilliseconds: String(Int64((gap.startSeconds * 1_000).rounded())),
                    ScarecrowEventMetadataKey.rangeEndMilliseconds: String(Int64((gap.endSeconds * 1_000).rounded())),
                ],
                timestamp: timestamp)
        }
    }

    private func clearAnnotationDrafts() {
        annotationNotes = ""
        annotationContext = ""
        annotationTasks = ""
        annotationSpeakerHints = ""
        recordingName = ""
        lastSpokenCommandConfirmation = nil
        appliedSpokenCommandTranscriptIDs = []
        annotationDraftSessionID = nil
    }

    private func nonemptyLines(_ value: String) -> [String] {
        value.split(whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
    }

    private func showCaptureFailure(_ message: String, retry: Bool) {
        errorMessage = message
        canRetry = retry
        captureState = .failure(message: message)
    }

    private func showDeliveryFailure(_ message: String, sessionID: String?, retry: Bool) {
        errorMessage = message
        canRetry = retry
        deliveryState = .failure(sessionID: sessionID, message: message)
    }

    private func clearFailure() {
        errorMessage = nil
        canRetry = false
        captureState = .idle
    }
}

@MainActor
public final class LiveScarecrowiOSAccountProvider: ScarecrowiOSAccountProviding {
    public init() {}

    public func accountState() async -> ScarecrowiOSAccountState {
        // Live capture and nearby delivery have no iCloud account prerequisite.
        .available
    }
}

@MainActor
public final class LiveScarecrowiOSMicrophoneProvider: ScarecrowiOSMicrophoneProviding {
    public init() {}

    public func currentState() -> ScarecrowiOSMicrophoneState {
        AVAudioApplication.shared.recordPermission == .granted ? .authorized :
            AVAudioApplication.shared.recordPermission == .denied ? .denied : .unknown
    }

    public func requestAccess() async -> ScarecrowiOSMicrophoneState {
        let granted = await withCheckedContinuation { continuation in
            AVAudioApplication.requestRecordPermission { allowed in
                continuation.resume(returning: allowed)
            }
        }
        return granted ? .authorized : .denied
    }
}

@MainActor
public final class LiveScarecrowiOSAudioRecorder: ScarecrowiOSLiveAudioRecording {
    private let speechEngine: ScarecrowSpeechEngine

    public var onTranscripts: (@Sendable ([ScarecrowSpeechTranscript]) -> Void)? {
        get { speechEngine.onTranscripts }
        set { speechEngine.onTranscripts = newValue }
    }

    public var onPeak: (@Sendable (Double) -> Void)? {
        get { speechEngine.onPeak }
        set { speechEngine.onPeak = newValue }
    }

    public init(url: URL) throws {
        speechEngine = ScarecrowSpeechEngine(url: url)
    }

    public var isRecording: Bool { speechEngine.isRecording }

    public func start() throws { try speechEngine.start() }

    public func pause() { speechEngine.pause() }

    public func resume() throws { try speechEngine.resume() }

    public func stop() { speechEngine.stop() }

    public func close() async -> ScarecrowSpeechCloseOutcome { await speechEngine.close() }
}

@MainActor
public final class LiveScarecrowiOSAudioRecorderProvider: ScarecrowiOSAudioRecorderProviding {
    public init() {}

    public func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
        return try LiveScarecrowiOSAudioRecorder(url: url)
    }
}

/// The three destinations exposed at the iPhone app root.
///
/// Inputs and nearby connection details intentionally live under Settings;
/// the shared destination model still describes those surfaces for the Mac
/// shell and cross-platform metadata.
public enum ScarecrowiOSRootDestination: String, CaseIterable, Hashable, Identifiable, Sendable {
    case capture
    case recordings
    case settings

    public var id: String { rawValue }

    public var sharedDestination: ScarecrowDesign.Destination {
        switch self {
        case .capture: return .capture
        case .recordings: return .recordings
        case .settings: return .settings
        }
    }

    public var title: String { sharedDestination.title }
    public var navigationIdentifier: String { sharedDestination.navigationIdentifier }
    public var pageIdentifier: String { sharedDestination.pageIdentifier }
    public var symbolName: String { sharedDestination.symbolName }
}

/// Stable identifiers for the surfaces consolidated under the iOS Settings tab.
public enum ScarecrowiOSSettingsSurface: String, CaseIterable, Identifiable, Sendable {
    case access
    case nearbyTransfer

    public var id: String { rawValue }
    public var accessibilityIdentifier: String { "scarecrow.settings.\(rawValue)" }
}

public struct ScarecrowiOSContentView: View {
    /// Exposed for contract tests so both native shells keep one Settings order.
    public static let settingsCards = ScarecrowDesign.settingsCards

    public static func showsIdleCaptureGuide(for state: ScarecrowiOSCaptureState) -> Bool {
        state == .idle
    }

    private struct SharePayload: Identifiable {
        let id = UUID()
        let url: URL
    }

    @ObservedObject private var model: ScarecrowiOSViewModel
    @StateObject private var nearby: ScarecrowiOSNearbyViewModel
    @State private var selection: ScarecrowiOSRootDestination = .capture
    @State private var activeAnnotationEditor: ScarecrowAnnotationAction?
    @StateObject private var metadataEditor = ScarecrowRecordingMetadataEditor()
    @State private var pendingPairingRemoval: ScarecrowPairingRemoval?
    @State private var liveTranscriptFollow = ScarecrowLiveTranscriptFollow()
    @State private var sharedAudio: SharePayload?
    @State private var shareError: String?
    @State private var isStartControlExpanded: Bool
    @State private var startControlPolicy = ScarecrowCaptureActionPolicy()
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @ScaledMetric(relativeTo: .largeTitle) private var idleGuidanceBaseSize: CGFloat = 56
    private let shareExporter = ScarecrowShareExporter()
    /// Upper bound on how long the collapse animation may run before the
    /// watchdog assumes its completion handler was dropped and starts anyway.
    /// Comfortably longer than the 0.35s collapse so it never races a normal run.
    private static let startControlWatchdogNanoseconds: UInt64 = 1_200_000_000
    /// How far past the tap the watchdog may still start the recorder. Suspending
    /// the app holds the sleeping task, so a resume can arrive arbitrarily late.
    private static let startControlWatchdogDeadline: TimeInterval = 2

    public init(model: ScarecrowiOSViewModel) {
        self.model = model
        _nearby = StateObject(wrappedValue: ScarecrowiOSNearbyViewModel())
        _isStartControlExpanded = State(initialValue: Self.showsIdleCaptureGuide(for: model.captureState))
    }

    public var body: some View {
        TabView(selection: $selection) {
            ForEach(ScarecrowiOSRootDestination.allCases) { destination in
                rootView(for: destination)
                    .tag(destination)
                    .tabItem {
                        Label(destination.title, systemImage: destination.symbolName)
                            .accessibilityIdentifier(destination.navigationIdentifier)
                    }
            }
        }
        .tint(Color.scarecrowAccent)
        .preferredColorScheme(.dark)
        .onChange(of: model.captureState) { _, state in
            if state == .idle, !startControlPolicy.isPending {
                isStartControlExpanded = true
            }
        }
        .onChange(of: model.deliveryState) { _, state in
            if case .success = state {
                // Nearby delivery records contact freshness in shared defaults.
                // Refresh the settings model as soon as delivery completes.
                nearby.refresh()
            }
        }
        .onChange(of: nearby.state) { _, state in
            // A new pairing makes waiting recordings deliverable right away.
            if state == .paired { model.schedulePendingDelivery() }
        }
        .sheet(item: $activeAnnotationEditor, onDismiss: {
            model.discardAnnotationEditor()
        }) { action in
            annotationEditor(for: action)
        }
        .sheet(item: Binding(
            get: { metadataEditor.target },
            set: { if $0 == nil { metadataEditor.close() } })
        ) { target in
            recordingMetadataEditor(target)
        }
        .sheet(item: $sharedAudio) { payload in
            ScarecrowSystemShareSheet(items: [payload.url])
        }
        .alert("Recover interrupted recording", isPresented: Binding(
            get: { model.hasIncompleteCaptureForRecovery },
            set: { _ in }
        )) {
            Button("Resume") {
                Task { await model.recoverIncompleteCapture(.resume) }
            }
            Button("Finalize") {
                Task { await model.recoverIncompleteCapture(.finalize) }
            }
            Button("Discard", role: .destructive) {
                Task { await model.recoverIncompleteCapture(.discard) }
            }
        } message: {
            Text(model.errorMessage ?? "Scarecrow found a recording that did not close. Choose whether to resume it, save the captured audio, or discard it.")
        }
        .alert("Audio could not be shared", isPresented: Binding(
            get: { shareError != nil },
            set: { if !$0 { shareError = nil } }
        )) {
            Button("OK", role: .cancel) { shareError = nil }
        } message: {
            Text(shareError ?? "The local recording is unavailable.")
        }
    }

    @ViewBuilder
    private func rootView(for destination: ScarecrowiOSRootDestination) -> some View {
        Group {
            switch destination {
            case .capture:
                NavigationStack {
                    Group {
                        if Self.showsIdleCaptureGuide(for: model.captureState), model.deliveryState == .idle {
                            idleCaptureGuide
                                .frame(maxWidth: .infinity, maxHeight: .infinity)
                        } else if model.captureState == .recording || model.isRecordingPaused {
                            VStack(alignment: .leading) {
                                captureCard
                            }
                            .padding()
                            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                        } else {
                            ScrollView {
                                VStack(alignment: .leading, spacing: 20) {
                                    captureCard
                                    if model.errorMessage != nil, model.canRetry {
                                        ScarecrowSessionCard {
                                            VStack(alignment: .leading, spacing: 10) {
                                                Button("Try again") {
                                                    Task { await model.retryUpload() }
                                                }
                                                .buttonStyle(.borderedProminent)
                                                .tint(Color.scarecrowAccent)
                                                .accessibilityIdentifier("scarecrow.retry")
                                            }
                                        }
                                    }
                                }
                                .padding()
                            }
                            .scrollIndicators(.hidden)
                        }
                    }
                    // Keep the Capture viewport full-width, including after a
                    // successful delivery when `captureCard` is intentionally empty.
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                    .background(Color.scarecrowBackground.ignoresSafeArea())
                    .safeAreaInset(edge: .bottom, spacing: 0) { captureRail }
                }
            case .recordings:
                recordingsScreen
            case .settings:
                settingsScreen
            }
        }
        .accessibilityIdentifier(destination.pageIdentifier)
    }

    private var captureRail: some View {
        VStack(spacing: 0) {
            if model.isClosingCapture {
                ProgressView("Finishing recording…")
                    .font(ScarecrowDesign.Typography.body)
                    .padding(8)
                    .accessibilityIdentifier("scarecrow.capture.finishing")
            }
            if model.pendingSaveCount > 0 || model.pendingSaveError != nil {
                HStack(alignment: .center, spacing: 12) {
                    VStack(alignment: .leading, spacing: 4) {
                        if model.pendingSaveCount > 0 {
                            Text("\(model.pendingSaveCount) recording\(model.pendingSaveCount == 1 ? "" : "s") waiting to save")
                        }
                        if let message = model.pendingSaveError { Text(message) }
                    }
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 0)
                    Button("Retry") { Task { await model.retryPendingSaves() } }
                        .buttonStyle(.bordered)
                        .tint(Color.scarecrowAccent)
                        .disabled(model.isRetryingPendingSave || model.pendingSaveCount == 0)
                        .accessibilityIdentifier("scarecrow.pendingSave.retry")
                }
                .padding(.horizontal)
                .padding(.vertical, 8)
                .accessibilityIdentifier("scarecrow.pendingSave")
            }
            annotationActionRow
                .padding(.horizontal)
                .padding(.vertical, 8)
            recordingRail
        }
        .background(Color.scarecrowBackground)
        .accessibilityIdentifier("scarecrow.captureRail")
    }

    private var recordingRail: some View {
        ScarecrowRecordingRail(
            isRecording: model.captureState == .recording,
            isExpanded: isStartControlExpanded,
            isEnabled: (model.captureState == .recording || model.isReadyToRecord || isSuccessful)
                && !startControlPolicy.isPending && !model.isClosingCapture,
            elapsed: timerText,
            accessibilityIdentifier: "scarecrow.captureRing",
            action: primaryCaptureAction
        ) {
            HStack(spacing: 8) {
                if model.captureState == .recording {
                    Button(model.isRecordingPaused ? "Resume" : "Pause") {
                        model.isRecordingPaused ? model.resumeRecording() : model.pauseRecording()
                    }
                    .buttonStyle(.bordered)
                    .tint(Color.scarecrowAccent)
                    .frame(minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                    .accessibilityIdentifier(model.isRecordingPaused
                        ? "scarecrow.resumeRecording"
                        : "scarecrow.pauseRecording")
                }
            }
        } trailing: {
            Text(timerText)
                .font(.body.monospacedDigit())
                .foregroundStyle(Color.scarecrowTextPrimary)
        }
        .background(Color.scarecrowBackground)
        .accessibilityIdentifier("scarecrow.recordingRail")
    }

    private func primaryCaptureAction() {
        if model.captureState == .recording {
            Task { await model.stopRecordingAndUpload() }
        } else {
            if isSuccessful { model.refreshForNewCapture() }
            handleStartPolicy(.startTapped(
                reduceMotion: reduceMotion,
                watchdogDeadline: Date().addingTimeInterval(Self.startControlWatchdogDeadline)))
        }
    }

    private func handleStartPolicy(_ event: ScarecrowCaptureActionPolicy.Event) {
        for effect in startControlPolicy.handle(event) {
            switch effect {
            case .collapseImmediately:
                isStartControlExpanded = false
            case let .beginCollapseAnimation(attempt):
                withAnimation(
                    .smooth(duration: 0.35),
                    completionCriteria: .logicallyComplete
                ) {
                    isStartControlExpanded = false
                } completion: {
                    handleStartPolicy(.animationCompleted(attempt: attempt))
                }
            case let .scheduleWatchdog(attempt):
                Task { @MainActor in
                    try? await Task.sleep(nanoseconds: Self.startControlWatchdogNanoseconds)
                    handleStartPolicy(.watchdogExpired(attempt: attempt, now: Date()))
                }
            case let .requestRecorderHandoff(attempt):
                handleStartPolicy(.recorderHandoff(
                    attempt: attempt,
                    captureIsIdle: model.captureState == .idle))
            case .startRecorder:
                model.startRecording()
            }
        }
    }

    private var accessCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: 12) {
                settingsCardTitle(.access)
                Text("Review recording access and nearby delivery.")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                ScarecrowAccessRow(
                    label: model.accountState == .available ? "READY" : "NEEDS ACTION",
                    detail: "Nearby delivery does not require iCloud",
                    symbolName: "checkmark.circle",
                    identifier: "scarecrow.icloudStatus")
                ScarecrowAccessRow(
                    label: model.microphoneState == .authorized ? "READY" : "NEEDS ACTION",
                    detail: model.microphoneState == .authorized ? "Microphone is ready" : "Microphone permission needed",
                    symbolName: model.microphoneState == .authorized ? "checkmark.circle" : "mic.slash",
                    identifier: "scarecrow.microphoneStatus")
                if model.microphoneState != .authorized {
                    Button("Allow Microphone") {
                        Task { await model.requestMicrophoneAccess() }
                    }
                    .buttonStyle(.bordered)
                    .tint(Color.scarecrowAccent)
                    .accessibilityIdentifier("scarecrow.allowMicrophone")
                }
            }
        }
        .accessibilityIdentifier(ScarecrowiOSSettingsSurface.access.accessibilityIdentifier)
    }

    @ViewBuilder
    private var captureCard: some View {
        if model.captureState == .recording || model.isRecordingPaused {
            ScarecrowSessionCard {
                VStack(alignment: .leading, spacing: 14) {
                    liveTranscriptDisplay
                    audioMeterDisplay
                    if model.isRecordingPaused {
                        Text("Recording is paused.")
                            .font(ScarecrowDesign.Typography.body)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        } else if case .uploading = model.deliveryState {
            ScarecrowSessionCard {
                VStack(alignment: .leading, spacing: 10) {
                    Text(uploadStatus)
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .accessibilityIdentifier("scarecrow.processingStatus")
                    if let progress = model.progress {
                        ProgressView(value: progress.fraction)
                            .tint(Color.scarecrowAccent)
                            .accessibilityIdentifier("scarecrow.uploadProgress")
                        Text("\(Int(progress.fraction * 100))%")
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                }
            }
        } else if case .failure(let message) = model.captureState {
            ScarecrowSessionCard {
                VStack(alignment: .leading, spacing: 10) {
                    Label("Capture needs attention", systemImage: "exclamationmark.triangle")
                        .font(ScarecrowDesign.Typography.section)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                    Text(message)
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    if !model.canRetry {
                        Text("Open Settings to review microphone access.")
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                }
            }
        } else if case .failure(_, let message) = model.deliveryState {
            ScarecrowSessionCard {
                VStack(alignment: .leading, spacing: 10) {
                    Label("Delivery needs attention", systemImage: "exclamationmark.triangle")
                        .font(ScarecrowDesign.Typography.section)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                    Text(message)
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
            }
        }
    }

    private var idleCaptureGuide: some View {
        GeometryReader { geometry in
            let responsiveSize = min(
                max(geometry.size.width * 0.16, idleGuidanceBaseSize),
                idleGuidanceBaseSize * 1.4)
            VStack(alignment: .leading, spacing: max(18, geometry.size.height * 0.035)) {
                Spacer(minLength: 0)
                Text("Ready when you are.")
                    .font(.system(size: responsiveSize, weight: .bold, design: .rounded))
                    .minimumScaleFactor(0.72)
                    .lineLimit(3)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                Text("Tap Start to begin a recording.")
                    .font(.title2.weight(.semibold))
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Text("Use Speakers, Context, Tasks, and Notes to keep key details with the recording.")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextMuted)
                Spacer(minLength: 0)
            }
            .padding(ScarecrowDesign.Metrics.standardPadding)
            .frame(width: geometry.size.width, height: geometry.size.height, alignment: .leading)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .accessibilityIdentifier("scarecrow.idleCaptureGuide")
    }

    private var audioMeterDisplay: some View {
        if model.captureState == .recording || model.isRecordingPaused {
            return AnyView(
                VStack(alignment: .leading, spacing: 6) {
                    Text("AUDIO LEVEL")
                        .font(ScarecrowDesign.Typography.eyebrow)
                        .tracking(1.1)
                        .foregroundStyle(Color.scarecrowTextMuted)
                    GeometryReader { geometry in
                        ZStack(alignment: .leading) {
                            RoundedRectangle(cornerRadius: 4)
                                .fill(Color.scarecrowBorder)
                            RoundedRectangle(cornerRadius: 4)
                                .fill(Color.scarecrowAccent)
                                .frame(width: geometry.size.width * ScarecrowAudioMeter.displayLevel(
                                    forLinearPeak: model.audioLevelMeter))
                        }
                    }
                    .frame(height: 8)
                    .frame(maxWidth: 210)
                }
            )
        }
        return AnyView(EmptyView())
    }

    private var liveTranscriptDisplay: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("LIVE TRANSCRIPT")
                .font(ScarecrowDesign.Typography.eyebrow)
                .tracking(1.1)
                .foregroundStyle(Color.scarecrowTextMuted)
            ScrollViewReader { transcriptProxy in
                ZStack(alignment: .bottomTrailing) {
                    ScrollView {
                        Text(model.liveTranscriptDisplayText.isEmpty ? "Listening..." : model.liveTranscriptDisplayText)
                            .font(.title3)
                            .foregroundStyle(Color.scarecrowTextPrimary)
                            .frame(maxWidth: .infinity, alignment: .topLeading)
                            .padding(12)
                        Color.clear
                            .frame(height: 1)
                            .id("scarecrow.liveTranscript.bottom")
                    }
                    .onScrollPhaseChange { _, phase in
                        // Only the reader's own drag or fling can end following; growth and
                        // our programmatic scrolls never do.
                        liveTranscriptFollow.scrollInteractionChanged(
                            userIsScrolling: phase == .tracking || phase == .interacting || phase == .decelerating)
                    }
                    .onScrollGeometryChange(for: Bool.self) { geometry in
                        ScarecrowLiveTranscriptFollow.isAtLiveEdge(
                            contentHeight: geometry.contentSize.height, visibleMaxY: geometry.visibleRect.maxY)
                    } action: { _, atLiveEdge in
                        liveTranscriptFollow.liveEdgeChanged(atLiveEdge: atLiveEdge)
                    }
                    .onChange(of: model.liveTranscriptDisplayText) { _, text in
                        if liveTranscriptFollow.transcriptChanged(isEmpty: text.isEmpty) {
                            transcriptProxy.scrollTo("scarecrow.liveTranscript.bottom", anchor: .bottom)
                        }
                    }
                    if !liveTranscriptFollow.isFollowing && !model.liveTranscriptDisplayText.isEmpty {
                        Button {
                            liveTranscriptFollow.jumpToLatest()
                            withAnimation(reduceMotion ? nil : .easeOut(duration: 0.2)) {
                                transcriptProxy.scrollTo("scarecrow.liveTranscript.bottom", anchor: .bottom)
                            }
                        } label: {
                            Label("Jump to latest", systemImage: "arrow.down")
                                .font(.caption.weight(.semibold))
                                .frame(minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
                                .padding(.horizontal, 12)
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(Color.scarecrowAccent)
                        .padding(8)
                        .accessibilityIdentifier("scarecrow.liveTranscript.jumpToLatest")
                    }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .layoutPriority(1)
            .background(Color.scarecrowBackground)
            .cornerRadius(6)
            .accessibilityIdentifier("scarecrow.liveTranscript")
            if let confirmation = model.lastSpokenCommandConfirmation {
                Label(confirmation, systemImage: "checkmark.circle")
                    .font(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.lastSpokenCommand")
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

    private var annotationActionRow: some View {
        HStack(spacing: 8) {
            ForEach(ScarecrowAnnotationAction.allCases) { action in
                Button {
                    model.beginAnnotationEditor(action)
                    activeAnnotationEditor = action
                } label: {
                    VStack(spacing: 2) {
                        Image(systemName: action.symbolName)
                        Text(action.title)
                            .font(.caption2)
                            .lineLimit(1)
                    }
                    .frame(maxWidth: .infinity)
                    .frame(height: ScarecrowDesign.Metrics.minimumHitTarget)
                }
                .buttonStyle(.bordered)
                .tint(Color.scarecrowAccent)
                .accessibilityLabel(action.title)
                .accessibilityIdentifier(action.accessibilityIdentifier)
            }
        }
        .accessibilityIdentifier("scarecrow.annotationActions")
    }

    @ViewBuilder
    private func annotationEditor(for action: ScarecrowAnnotationAction) -> some View {
        NavigationStack {
            Form {
                switch action {
                case .speaker:
                    Section("Speaker hints") {
                        TextEditor(text: $model.annotationEditorDraft)
                            .frame(minHeight: 140)
                            .accessibilityIdentifier("scarecrow.annotationSpeakerHints")
                    }
                case .context:
                    Section("Context") {
                        TextEditor(text: $model.annotationEditorDraft)
                            .frame(minHeight: 180)
                            .accessibilityIdentifier("scarecrow.annotationContext")
                    }
                case .task:
                    Section("Tasks") {
                        TextEditor(text: $model.annotationEditorDraft)
                            .frame(minHeight: 180)
                            .accessibilityIdentifier("scarecrow.annotationTasks")
                    }
                case .note:
                    Section("Notes") {
                        TextEditor(text: $model.annotationEditorDraft)
                            .frame(minHeight: 180)
                            .accessibilityIdentifier("scarecrow.annotationNotes")
                    }
                }
            }
            .scrollContentBackground(.hidden)
            .background(Color.scarecrowBackground)
            .navigationTitle(action.title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") {
                        model.commitAnnotationEditor(action)
                        activeAnnotationEditor = nil
                    }
                        .accessibilityIdentifier("scarecrow.annotationEditor.done")
                }
            }
        }
        .presentationDetents([.medium])
        .preferredColorScheme(.dark)
    }

    private var timerText: String {
        let totalSeconds = max(0, Int(model.elapsedSeconds.rounded(.down)))
        return String(format: "%02d:%02d", totalSeconds / 60, totalSeconds % 60)
    }

    private var uploadStatus: String {
        model.progress?.message ?? "Preparing recording"
    }

    private var isSuccessful: Bool {
        if case .success = model.deliveryState { return true }
        return false
    }

    private var recordingsScreen: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if case .unavailable(let message) = model.recordingCatalogState {
                        ScarecrowSessionCard {
                            VStack(alignment: .leading, spacing: 8) {
                                Label("Recordings unavailable", systemImage: "exclamationmark.triangle")
                                    .font(ScarecrowDesign.Typography.section)
                                    .foregroundStyle(Color.scarecrowTextPrimary)
                                Text(message)
                                    .font(ScarecrowDesign.Typography.body)
                                    .foregroundStyle(Color.scarecrowTextSecondary)
                            }
                        }
                        .accessibilityIdentifier("scarecrow.recordings.unavailable")
                    } else if model.recordingCatalogState == .loading && model.recordings.isEmpty {
                        ProgressView("Loading recordings")
                            .frame(maxWidth: .infinity, alignment: .center)
                            .accessibilityIdentifier("scarecrow.recordings.loading")
                    } else if model.recordings.isEmpty {
                        ScarecrowSessionCard {
                            VStack(alignment: .leading, spacing: 8) {
                                Label("No recordings yet", systemImage: "waveform")
                                    .font(ScarecrowDesign.Typography.section)
                                    .foregroundStyle(Color.scarecrowTextPrimary)
                                Text("Completed and pending captures will appear here after you record them.")
                                    .font(ScarecrowDesign.Typography.body)
                                    .foregroundStyle(Color.scarecrowTextSecondary)
                            }
                        }
                        .accessibilityIdentifier("scarecrow.recordings.empty")
                    } else {
                        LazyVStack(spacing: 12) {
                            if model.pendingDeliveryCount > 0 {
                                retryAllButton
                            }
                            ForEach(model.recordings) { recording in
                                recordingRow(recording)
                            }
                        }
                    }
                }
                .padding()
            }
            .scrollIndicators(.hidden)
            .background(Color.scarecrowBackground.ignoresSafeArea())
            .task { await model.refreshRecordings() }
        }
        .accessibilityIdentifier(ScarecrowDesign.Destination.recordings.pageIdentifier)
    }

    private var retryAllButton: some View {
        Button {
            Task { await model.retryAllPending() }
        } label: {
            Label(
                model.isDeliveringPending ? "Sending to Mac…" : "Retry all (\(model.pendingDeliveryCount))",
                systemImage: "arrow.clockwise")
                .frame(maxWidth: .infinity)
        }
        .buttonStyle(.borderedProminent)
        .tint(Color.scarecrowAccent)
        .disabled(model.isDeliveringPending)
        .accessibilityIdentifier("scarecrow.recordings.retryAll")
    }

    private func recordingRow(_ recording: ScarecrowRecordingCatalogItem) -> some View {
        ScarecrowSessionCard {
            HStack(alignment: .top, spacing: 12) {
                Image(systemName: recording.location == .both || recording.location == .mac ? "checkmark.circle.fill" : "waveform")
                    .foregroundStyle(Color.scarecrowAccent)
                VStack(alignment: .leading, spacing: 5) {
                    Text(recording.displayTitle ?? recording.createdAt.formatted(date: .abbreviated, time: .shortened))
                        .font(ScarecrowDesign.Typography.section)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                    if recording.displayTitle != nil {
                        Text(recording.createdAt.formatted(date: .abbreviated, time: .shortened))
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                    Text(ByteCountFormatter.string(fromByteCount: recording.audioByteCount, countStyle: .file))
                        .font(.caption.monospacedDigit())
                        .foregroundStyle(Color.scarecrowTextMuted)
                    HStack(spacing: 8) {
                        Label(recording.location.rawValue, systemImage: "internaldrive")
                            .accessibilityIdentifier("scarecrow.recording.location.\(recording.sessionID)")
                        Text(recording.transferBadge.rawValue)
                            .foregroundStyle(recording.state == .failed ? Color.scarecrowError : Color.scarecrowAccent)
                            .accessibilityIdentifier("scarecrow.recording.transfer.\(recording.sessionID)")
                    }
                    .font(ScarecrowDesign.Typography.body)
                    if let details = recording.details {
                        Text(details)
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                            .lineLimit(2)
                    }
                    if recording.state == .failed, let lastError = recording.lastError {
                        Text(lastError)
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                            .lineLimit(2)
                    }
                    if recording.state == .failed, recording.enabledActions.contains(.retryToMac) {
                        Button("Retry") {
                            Task { await model.retryUpload(sessionID: recording.sessionID) }
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(Color.scarecrowAccent)
                        .accessibilityIdentifier("scarecrow.recording.retry.\(recording.sessionID)")
                    }
                }
                Spacer(minLength: 0)
            }
        }
        .contextMenu {
            if recording.enabledActions.contains(.rename) {
                Button("Rename", systemImage: "pencil") {
                    metadataEditor.begin(recording, field: .title)
                }
            }
            if recording.enabledActions.contains(.editDetails) {
                Button("Edit Details", systemImage: "note.text") {
                    metadataEditor.begin(recording, field: .details)
                }
            }
            if recording.enabledActions.contains(.shareAudio) {
                Button("Share Audio", systemImage: "square.and.arrow.up") {
                    share(recording)
                }
            }
            if recording.enabledActions.contains(.sendToMac) {
                Button("Send to Mac", systemImage: "arrow.up.circle") {
                    Task { await model.retryUpload(sessionID: recording.sessionID) }
                }
            }
            if recording.enabledActions.contains(.retryToMac) {
                Button("Retry to Mac", systemImage: "arrow.clockwise") {
                    Task { await model.retryUpload(sessionID: recording.sessionID) }
                }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.recording.\(recording.sessionID)")
    }

    private func share(_ recording: ScarecrowRecordingCatalogItem) {
        Task {
            do {
                let sourceURL = try await model.shareableRecordingAssetURL(sessionID: recording.sessionID)
                let record = try await modelRecording(recording)
                sharedAudio = SharePayload(url: try await shareExporter.export(record: record, sourceURL: sourceURL))
            } catch {
                shareError = error.localizedDescription
            }
        }
    }

    private func modelRecording(_ item: ScarecrowRecordingCatalogItem) async throws -> ScarecrowRecordingLibraryRecord {
        let transferState: ScarecrowRecordingTransferState = switch item.transferBadge {
        case .readyToSend: .waiting
        case .sending: .sending
        case .waitingForMac: .awaitingReceipt
        case .onMac: .sent
        case .needsRetry, .cannotSend: .needsRetry
        }
        return ScarecrowRecordingLibraryRecord(
            sessionID: item.sessionID,
            createdAt: item.createdAt,
            audioByteCount: item.audioByteCount,
            audioSHA256: "validated-by-library",
            displayTitle: item.displayTitle,
            details: item.details,
            hasVerifiedIPhoneAsset: item.location == .iPhone || item.location == .both,
            hasVerifiedMacAsset: item.location == .mac || item.location == .both,
            transferState: transferState)
    }

    private func recordingMetadataEditor(_ target: ScarecrowRecordingMetadataEditor.Target) -> some View {
        let recording = target.recording
        let showsDetailsContext = target.field == .details
        let prompt = showsDetailsContext ? "Recording details" : "Recording name"
        return NavigationStack {
            Form {
                if showsDetailsContext {
                    Section("Selected recording") {
                        Text(recording.displayTitle ?? "Untitled recording")
                            .font(.headline)
                        LabeledContent(
                            "Recorded",
                            value: recording.createdAt.formatted(date: .abbreviated, time: .shortened))
                        LabeledContent("Location", value: recording.location.rawValue)
                    }
                    Section("Details") {
                        ZStack(alignment: .topLeading) {
                            if metadataEditor.draft.isEmpty {
                                Text("Add context, topics, or follow-up notes for this recording.")
                                    .foregroundStyle(Color.scarecrowTextSecondary)
                                    .padding(.horizontal, 5)
                                    .padding(.vertical, 8)
                                    .allowsHitTesting(false)
                            }
                            TextEditor(text: $metadataEditor.draft)
                                .frame(minHeight: 160)
                                .accessibilityLabel(prompt)
                        }
                    }
                } else {
                    TextEditor(text: $metadataEditor.draft)
                        .frame(minHeight: 160)
                        .accessibilityLabel(prompt)
                }
                if let error = metadataEditor.errorMessage {
                    Section {
                        Label(error, systemImage: "exclamationmark.triangle")
                            .foregroundStyle(Color.scarecrowError)
                            .accessibilityIdentifier("scarecrow.recording.metadata.error")
                    }
                }
            }
            // The draft stays exactly as submitted until the save resolves.
            .disabled(metadataEditor.isSaving)
            .navigationTitle(showsDetailsContext ? "Edit Details" : "Rename Recording")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { metadataEditor.close() }
                        .disabled(metadataEditor.isSaving)
                }
                ToolbarItem(placement: .confirmationAction) {
                    if metadataEditor.isSaving {
                        ProgressView()
                            .accessibilityLabel("Saving")
                    } else {
                        Button("Save") {
                            Task { await metadataEditor.save(using: model) }
                        }
                        .accessibilityIdentifier("scarecrow.recording.metadata.save")
                    }
                }
            }
        }
        .interactiveDismissDisabled(metadataEditor.isSaving)
        .preferredColorScheme(.dark)
        .accessibilityIdentifier("scarecrow.recording.metadata.\(recording.sessionID)")
    }

    private var settingsScreen: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    ForEach(Self.settingsCards) { card in
                        settingsCard(for: card)
                    }
                }
                .padding()
            }
            .background(Color.scarecrowBackground.ignoresSafeArea())
            .onAppear { nearby.refresh() }
        }
        .accessibilityIdentifier(ScarecrowDesign.Destination.settings.pageIdentifier)
    }

    @ViewBuilder
    private func settingsCard(for card: ScarecrowDesign.SettingsCard) -> some View {
        switch card {
        case .deviceAndTransfer:
            deviceAndTransferCard
        case .recordings:
            recordingsSettingsCard
        case .access:
            accessCard
        }
    }

    private var deviceAndTransferCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: 12) {
                settingsCardTitle(.deviceAndTransfer)
                Text("Recordings go only to your paired Mac over Nearby. If it is not nearby, they wait on this iPhone and send when it is.")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                VStack(alignment: .leading, spacing: 4) {
                    Text("This iPhone name").font(.caption.weight(.semibold))
                    TextField(
                        "This iPhone name",
                        text: Binding(
                            get: { nearby.localDisplayNameDraft },
                            set: { nearby.updateLocalDisplayNameDraft($0) }))
                        .textFieldStyle(.roundedBorder)
                        .onSubmit { nearby.commitLocalDisplayNameDraft() }
                        .accessibilityIdentifier("scarecrow.pairing.localDisplayName")
                    Text("Shown on your Mac")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    if nearby.state == .paired {
                        Text("Re-pair updates the name on your Mac.")
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                }
                deviceDetails
                if case .confirming(let code) = nearby.state {
                    Text(code)
                        .font(.title.monospacedDigit().weight(.bold))
                        .accessibilityIdentifier("scarecrow.pairingCode")
                    Text("Confirm only if the same 8-digit code is visible on the Mac.")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    HStack {
                        Button("Confirm") { nearby.confirm() }
                            .buttonStyle(.borderedProminent)
                            .accessibilityIdentifier("scarecrow.pairing.confirm")
                        Button("Doesn’t Match", role: .destructive) { nearby.deny() }
                            .buttonStyle(.bordered)
                    }
                } else if nearby.state == .paired {
                    HStack {
                        Button("Re-pair") { pendingPairingRemoval = .rePair }
                        Button("Forget Mac", role: .destructive) { pendingPairingRemoval = .forget }
                    }
                    .buttonStyle(.bordered)
                } else {
                    Button("Set Up Nearby Transfer") { nearby.startPairing() }
                        .disabled(nearby.state == .discovering)
                        .buttonStyle(.borderedProminent)
                        .accessibilityIdentifier("scarecrow.pairing.start")
                }
            }
        }
        .accessibilityIdentifier(ScarecrowiOSSettingsSurface.nearbyTransfer.accessibilityIdentifier)
        .confirmationDialog(
            "Remove the saved Mac pairing?",
            isPresented: Binding(
                get: { pendingPairingRemoval != nil },
                set: { if !$0 { pendingPairingRemoval = nil } }),
            titleVisibility: .visible,
            presenting: pendingPairingRemoval
        ) { action in
            Button(action == .rePair ? "Remove and Re-pair" : "Forget Mac", role: .destructive) {
                resolvePairingRemoval(confirmed: true)
            }
            .accessibilityIdentifier("scarecrow.pairing.removal.confirm")
            Button("Cancel", role: .cancel) { resolvePairingRemoval(confirmed: false) }
        } message: { action in
            Text(action == .rePair
                 ? "The saved pairing will be removed. You’ll need to confirm a new code on both devices."
                 : "The saved pairing will be removed. Recordings will wait on this iPhone until you pair again.")
        }
    }

    private func resolvePairingRemoval(confirmed: Bool) {
        ScarecrowPairingRemoval.resolve(
            &pendingPairingRemoval, confirmed: confirmed,
            rePair: { nearby.forget(); nearby.startPairing() },
            forget: { nearby.forget() })
    }

    private var recordingsSettingsCard: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: 12) {
                settingsCardTitle(.recordings)
                LabeledContent("Local recordings", value: localRecordings.count.formatted())
                LabeledContent(
                    "Local audio",
                    value: ByteCountFormatter.string(
                        fromByteCount: localAudioByteCount,
                        countStyle: .file))
                Text(recordingStorageDetail)
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            .font(.caption)
        }
        .accessibilityIdentifier("scarecrow.settings.recordings")
    }

    private var localRecordings: [ScarecrowRecordingCatalogItem] {
        model.recordings.filter { $0.location == .iPhone || $0.location == .both }
    }

    private var localAudioByteCount: Int64 {
        localRecordings.reduce(0) { $0 + $1.audioByteCount }
    }

    private var recordingStorageDetail: String {
        switch model.recordingCatalogState {
        case .loading:
            return "Checking local recording storage."
        case .unavailable:
            return "Local storage details will appear when the recording catalog is available."
        case .available where localRecordings.isEmpty:
            return "New recordings stay on this iPhone until transfer to your Mac is confirmed."
        case .available:
            return "\(localRecordings.count) recording\(localRecordings.count == 1 ? "" : "s") remain on this iPhone until transfer is confirmed."
        }
    }

    private var deviceDetails: some View {
        VStack(alignment: .leading, spacing: 7) {
            LabeledContent("Paired Mac", value: nearby.peerDisplayName ?? "Not paired")
            LabeledContent("Connection", value: nearby.status)
                .accessibilityIdentifier("scarecrow.pairing.status")
            if let pairedAt = nearby.pairedAt {
                LabeledContent(
                    "Paired",
                    value: pairedAt.formatted(date: .abbreviated, time: .shortened))
            } else {
                LabeledContent("Paired", value: "Not paired")
            }
            if let lastSeenAt = nearby.lastSeenAt {
                LabeledContent(
                    "Last direct contact",
                    value: lastSeenAt.formatted(date: .abbreviated, time: .shortened))
            } else {
                LabeledContent("Last direct contact", value: "None yet")
            }
        }
        .font(.caption)
        .foregroundStyle(Color.scarecrowTextSecondary)
    }

    private func settingsCardTitle(_ card: ScarecrowDesign.SettingsCard) -> some View {
        HStack(spacing: 8) {
            Image(systemName: card.symbolName)
                .foregroundStyle(Color.scarecrowAccent)
                .accessibilityHidden(true)
            Text(card.title)
                .font(ScarecrowDesign.Typography.section)
                .foregroundStyle(Color.scarecrowTextPrimary)
        }
        .accessibilityElement(children: .combine)
    }

}

private struct ScarecrowAccessRow: View {
    let label: String
    let detail: String
    let symbolName: String
    let identifier: String

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: symbolName)
                .foregroundStyle(Color.scarecrowAccent)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(label)
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .tracking(1.1)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Text(detail)
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextPrimary)
            }
            Spacer(minLength: 0)
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier(identifier)
        .accessibilityLabel(label)
        .accessibilityValue(detail)
    }
}

extension ScarecrowiOSViewModel {
    public func refreshForNewCapture() {
        captureState = .idle
        deliveryState = .idle
        progress = nil
        errorMessage = nil
        canRetry = false
    }
}

private struct ScarecrowSystemShareSheet: UIViewControllerRepresentable {
    let items: [Any]

    func makeUIViewController(context: Context) -> UIActivityViewController {
        UIActivityViewController(activityItems: items, applicationActivities: nil)
    }

    func updateUIViewController(_ controller: UIActivityViewController, context: Context) {}
}

@main
struct ScarecrowiOSApp: App {
    @StateObject private var model: ScarecrowiOSViewModel
    @Environment(\.scenePhase) private var scenePhase

    init() {
        ScarecrowLog.bootstrapForApp("ios")
        let captureDirectory = ScarecrowiOSViewModel.activeCaptureDirectory
        let viewModel: ScarecrowiOSViewModel
        if ProcessInfo.processInfo.environment["XCTestConfigurationFilePath"] != nil {
            viewModel = ScarecrowiOSViewModel(
                account: ScarecrowiOSTestHostAccount(),
                microphone: ScarecrowiOSTestHostMicrophone(),
                recorderFactory: ScarecrowiOSTestHostRecorderFactory(),
                uploader: ScarecrowiOSTestHostUploader(),
                fileDirectory: captureDirectory)
        } else {
            viewModel = ScarecrowiOSViewModel(
                account: LiveScarecrowiOSAccountProvider(),
                microphone: LiveScarecrowiOSMicrophoneProvider(),
                recorderFactory: LiveScarecrowiOSAudioRecorderProvider(),
                uploader: LiveScarecrowiOSUploader(),
                backgroundTasks: LiveScarecrowBackgroundTasks(),
                fileDirectory: captureDirectory)
        }
        viewModel.discoverIncompleteCaptureAtLaunch()
        _model = StateObject(wrappedValue: viewModel)
    }

    var body: some Scene {
        WindowGroup {
            ScarecrowiOSContentView(model: model)
                .task { await model.refreshPreflight() }
        }
        .onChange(of: scenePhase) { _, phase in
            // Launch is covered after prepare() in refreshPreflight; the
            // single-flight guard drops a second trigger while one runs.
            if phase == .active { model.schedulePendingDelivery() }
        }
    }
}

@MainActor
private struct ScarecrowiOSTestHostAccount: ScarecrowiOSAccountProviding {
    func accountState() async -> ScarecrowiOSAccountState { .unavailable }
}

@MainActor
private struct ScarecrowiOSTestHostMicrophone: ScarecrowiOSMicrophoneProviding {
    func currentState() -> ScarecrowiOSMicrophoneState { .unknown }
    func requestAccess() async -> ScarecrowiOSMicrophoneState { .denied }
}

@MainActor
private struct ScarecrowiOSTestHostRecorderFactory: ScarecrowiOSAudioRecorderProviding {
    func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
        throw ScarecrowCloudError.transport("Test host has no audio recorder")
    }
}

@MainActor
private final class ScarecrowiOSTestHostUploader: @unchecked Sendable, ScarecrowiOSUploadProviding {
    func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult {
        throw ScarecrowCloudError.transport("Test host cannot upload recordings")
    }
}
