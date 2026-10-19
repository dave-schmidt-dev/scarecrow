import AVFoundation
import Combine
import CryptoKit
import Foundation
import ScarecrowShared
import SwiftUI
import UIKit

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
    @Published public internal(set) var captureState: ScarecrowiOSCaptureState = .idle
    @Published public internal(set) var deliveryState: ScarecrowiOSDeliveryState = .idle
    @Published public internal(set) var progress: ScarecrowProgress?
    @Published public internal(set) var elapsedSeconds: TimeInterval = 0
    @Published public internal(set) var errorMessage: String?
    @Published public internal(set) var canRetry = false
    @Published public internal(set) var liveTranscripts: [ScarecrowSpeechTranscript] = []
    @Published public private(set) var audioLevelMeter: Double = 0.0
    @Published public private(set) var recordings: [ScarecrowRecordingCatalogItem] = []
    @Published public private(set) var recordingCatalogState: ScarecrowRecordingCatalogState = .loading
    @Published public internal(set) var isRecordingPaused = false
    @Published public internal(set) var lastSpokenCommandConfirmation: String?
    /// A mid-recording capture or transcription problem, shown in the recording card.
    @Published public internal(set) var captureNotice: ScarecrowCaptureNotice?
    /// A capture discovered during app initialization. It remains pending until
    /// the person using the app chooses how to recover it.
    @Published public private(set) var incompleteCaptureForRecovery: URL?
    /// True while a sequential drain of pending recordings is running.
    @Published public internal(set) var isDeliveringPending = false
    @Published public var annotationNotes: String = ""
    @Published public var annotationContext: String = ""
    @Published public var annotationTasks: String = ""
    @Published public var annotationSpeakerHints: String = ""
    @Published public var recordingName: String = ""

    private let account: any ScarecrowiOSAccountProviding
    private let microphone: any ScarecrowiOSMicrophoneProviding
    private let recorderFactory: any ScarecrowiOSAudioRecorderProviding
    let uploader: any ScarecrowiOSUploadProviding
    let backgroundTasks: any ScarecrowBackgroundTasking
    var pendingDeliveryTask: Task<Void, Never>?
    private let fileDirectory: URL
    private let sessionIDProvider: () -> String
    let dateProvider: () -> Date
    private let recoveredRecorderProvider: (URL) throws -> any ScarecrowiOSLiveAudioRecording
    var recorder: (any ScarecrowiOSAudioRecording)?
    lazy var enrollment = ScarecrowCaptureEnrollment(directory: fileDirectory)
    @Published public internal(set) var pendingSaveCount = 0
    @Published public internal(set) var pendingSaveError: String?
    @Published public internal(set) var isRetryingPendingSave = false
    @Published public internal(set) var isClosingCapture = false
    var closingCaptureGeneration: Int?
    var audioOwnershipUnproven = false
    var recordingURL: URL?
    var pendingUploads: [String: PendingUpload] = [:]
    var pendingUploadOperationGenerations: [String: Int] = [:]
    var deliveryOperationGeneration = 0
    var annotationDraftSessionID: String?
    var elapsedTickerTask: Task<Void, Never>?
    var recordingStartedAt: Date?
    var activeSegmentStartedAt: Date?
    var accumulatedActiveSeconds: TimeInterval = 0
    var appliedSpokenCommandTranscriptIDs: Set<String> = []
    private var recoveredRecorder: (any ScarecrowiOSLiveAudioRecording)?
    /// Immutable, capture-local facts. Draft fields remain editable UI state;
    /// only accepted events ever enter the canonical sidecar.
    var acceptedCaptureEvents: [ScarecrowSessionEvent] = []
    var acceptedAnnotationValues: [ScarecrowAnnotationAction: String] = [:]
    var acceptedTitle: String?
    var acceptedDetails: String?
    var acceptedTranscriptTexts: [String: String] = [:]
    var nextCaptureCommitSequence: Int64 = 0
    var captureGeneration = 0
    var frozenCaptureGeneration: Int?
    var activeAnnotationEditor: ScarecrowAnnotationAction?
    @Published public var annotationEditorDraft: String = ""

    struct PendingUpload {
        let sessionID: String
        let createdAt: Date
        let audioURL: URL
        let manifestURL: URL
        let byteCount: Int64
        let audioSHA256: String
    }

    private func beginCaptureEvents() {
        captureGeneration += 1
        captureNotice = nil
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
            // The engine stays paused with its WAV open, so keep the card (and
            // Stop) on screen: Resume can retry and Stop saves what was captured.
            captureNotice = ScarecrowCaptureNotice(
                .captureFailed(message: "Could not resume recording: \(error.localizedDescription)"))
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
        recorder.onCaptureIssue = { [weak self] issue in
            DispatchQueue.main.async {
                self?.receiveCaptureIssue(issue, generation: generation)
            }
        }
    }

    private func receiveCaptureIssue(_ issue: ScarecrowSpeechCaptureIssue, generation: Int) {
        guard generation == captureGeneration, frozenCaptureGeneration != generation,
              captureState == .recording else { return }
        let notice = ScarecrowCaptureNotice(issue)
        if let current = captureNotice, current.rank > notice.rank { return }
        captureNotice = notice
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
