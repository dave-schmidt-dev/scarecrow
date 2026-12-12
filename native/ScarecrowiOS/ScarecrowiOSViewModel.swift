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
        try? fileManager.setAttributes([.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication], ofItemAtPath: directory.path)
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
    @Published public internal(set) var audioSampleFrameCount: Int64 = 0
    @Published public internal(set) var speechModelState: ScarecrowSpeechModelState = .checking
    @Published public private(set) var recordings: [ScarecrowRecordingCatalogItem] = []
    @Published public internal(set) var incompleteLegacyRecoverySessionIDs: [String] = []
    @Published public private(set) var recordingCatalogState: ScarecrowRecordingCatalogState = .loading
    @Published public internal(set) var savedRecordingDetail: ScarecrowSavedRecordingDetail?
    @Published public internal(set) var savedRecordingDetailSessionID: String?
    @Published public internal(set) var savedRecordingDetailError: String?
    @Published public internal(set) var isLoadingSavedRecordingDetail = false
    public let savedLinePlayback = ScarecrowSavedLinePlaybackOwner()
    var savedRecordingDetailGeneration = 0
    @Published public internal(set) var isRecordingPaused = false
    @Published public internal(set) var lastSpokenCommandConfirmation: String?
    /// A mid-recording capture or transcription problem, shown in the recording card.
    @Published public internal(set) var captureNotice: ScarecrowCaptureNotice?
    /// Durable capture transitions for the recording that is currently active.
    @Published public internal(set) var captureTransitionRecords: [ScarecrowCaptureTransitionRecord] = []
    var captureTransitionSummaries: [ScarecrowCaptureTransitionSummary] {
        ScarecrowCaptureTransitionSummary.completed(from: captureTransitionRecords)
    }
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
    var pendingSaveRecoveryTask: Task<Void, Never>?
    private let fileDirectory: URL
    private let sessionIDProvider: () -> String
    let dateProvider: () -> Date
    let transcriptCatchUpFactory: @MainActor () -> ScarecrowTranscriptCatchUp
    private let captureJournalDurability: ScarecrowRecordingDurability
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
    var captureJournal: ScarecrowCaptureJournal?
    var captureJournalIsLegacy = false
    var transcriptRecoveryInFlight: Set<String> = []
    var captureJournalRecoveryRequiredBySession: [String: Set<String>] = [:]
    private var recoveredRecorder: (any ScarecrowiOSLiveAudioRecording)?
    private struct BackgroundCaptureCheckpoint {
        let date: Date
        let sampleFrame: Int64
        let recorderID: ObjectIdentifier
        let generation: Int
    }
    private var backgroundCaptureCheckpoint: BackgroundCaptureCheckpoint?
    private var backgroundCaptureConfirmationTask: Task<Void, Never>?
    private static let minimumBackgroundCaptureCheckInterval: TimeInterval = 0.25
    // Audio drains every 10 ms; tolerate long scheduling delays before calling input stalled.
    private static let staleWriterProgressThreshold: TimeInterval = 1.0
    // Give the foreground audio tap one bounded half-second to produce fresh WAV frames.
    private static let foregroundCaptureConfirmationNanoseconds: UInt64 = 500_000_000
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
        cancelBackgroundCaptureConfirmation()
        captureNotice = nil
        audioSampleFrameCount = 0
        audioLevelMeter = 0
        speechModelState = .checking
        backgroundCaptureCheckpoint = nil
        captureTransitionRecords = []
        frozenCaptureGeneration = nil
        acceptedCaptureEvents = []
        acceptedAnnotationValues = [:]
        acceptedTitle = nil
        acceptedDetails = nil
        acceptedTranscriptTexts = [:]
        nextCaptureCommitSequence = 0
        activeAnnotationEditor = nil
        annotationEditorDraft = ""
        closeSavedRecording()
        syncSavedLinePlaybackCaptureInterlock()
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
        captureJournalDurability: ScarecrowRecordingDurability = .init(),
        transcriptCatchUpFactory: @escaping @MainActor () -> ScarecrowTranscriptCatchUp = {
            ScarecrowTranscriptCatchUp()
        },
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
        self.captureJournalDurability = captureJournalDurability
        self.transcriptCatchUpFactory = transcriptCatchUpFactory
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
            await refreshRecordings()
            return
        }
        schedulePendingSaveRecovery()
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
                let localOnlyReasons = await uploader.recordingLocalOnlyReasons()
                incompleteLegacyRecoverySessionIDs = libraryRecords
                    .filter(Self.isEligibleLegacyRecoveryRecord)
                    .map(\.sessionID)
                recordings = recordingCatalogItems(libraryRecords, localOnlyReasons: localOnlyReasons)
                    .sorted { $0.createdAt > $1.createdAt }
            } else {
                incompleteLegacyRecoverySessionIDs = []
                let localOnlyReasons = await uploader.recordingLocalOnlyReasons()
                let packages = try await uploader.recordingPackages()
                recordings = recordingCatalogItems(packages, localOnlyReasons: localOnlyReasons)
                    .sorted { $0.createdAt > $1.createdAt }
            }
            updatePendingSaveCount()
            recordingCatalogState = .available
        } catch {
            incompleteLegacyRecoverySessionIDs = []
            updatePendingSaveCount()
            recordings = []
            recordingCatalogState = .unavailable("Recordings could not be loaded. Try again.")
        }
    }

    private static func isEligibleLegacyRecoveryRecord(_ record: ScarecrowRecordingLibraryRecord) -> Bool {
        record.isIncomplete && record.hasVerifiedIPhoneAsset && !record.hasVerifiedMacAsset
            && record.transferState == .waiting && !record.isQuarantined
            && !record.isEventSidecarUnavailable && record.derivedEventsFileName == nil
            && record.hasValidDerivedEventsFileName
    }

    func updatePendingSaveCount() {
        pendingSaveCount = enrollment.pendingSaves.count + incompleteLegacyRecoverySessionIDs.count
    }

    func makeCaptureJournal(audioURL: URL, sessionID: String, createdAt: Date) -> ScarecrowCaptureJournal {
        ScarecrowCaptureJournal(
            audioURL: audioURL, sessionID: sessionID, createdAt: createdAt,
            durability: captureJournalDurability)
    }

    func requireCaptureJournalRecovery(_ reason: String, sessionID: String? = nil) {
        guard let sessionID = sessionID ?? captureJournal?.sessionID else { return }
        captureJournalRecoveryRequiredBySession[sessionID, default: []].insert(reason)
    }

    func resolveCaptureJournalRecovery(_ reason: String, sessionID: String) {
        captureJournalRecoveryRequiredBySession[sessionID]?.remove(reason)
        if captureJournalRecoveryRequiredBySession[sessionID]?.isEmpty == true {
            captureJournalRecoveryRequiredBySession[sessionID] = nil
        }
    }

    func captureJournalRequiresRecovery(sessionID: String) -> Bool {
        captureJournalRecoveryRequiredBySession[sessionID]?.isEmpty == false
    }

    /// Scans the durable Application Support capture root during launch. The
    /// speech engine performs the marker-aware scan; this model retains the
    /// returned engine until the recovery decision is made in the UI.
    public func discoverIncompleteCaptureAtLaunch() {
        guard incompleteCaptureForRecovery == nil else { return }
        do {
            try enrollment.restore()
            updatePendingSaveCount()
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
                let recoveredID = captureURL.deletingPathExtension().lastPathComponent
                    .replacingOccurrences(of: "scarecrow-", with: "", options: .anchored)
                let startedAt = recoveredCaptureCreatedAt(at: captureURL)
                let journalExisted = try ScarecrowCaptureJournal.load(from: captureURL) != nil
                let journal = makeCaptureJournal(audioURL: captureURL, sessionID: recoveredID, createdAt: startedAt)
                try journal.restore()
                if !journalExisted { try journal.markLegacyProvenance() }
                if let original = enrollment.intents[recoveredID] {
                    try journal.seedExistingEvents(original.eventsAsset.events,
                                                   title: original.displayTitle, details: original.details)
                }
                if !journalExisted { try journal.persist() }
                captureJournal = journal
                captureJournalIsLegacy = journal.state.isLegacyProvenance
                try recoveredRecorder.start()
                recorder = recoveredRecorder
                recordingURL = captureURL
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
                restoreCaptureJournalPresentation(journal.state)
                do { try mergeDurableCaptureTransitions(from: captureURL) }
                catch { captureNotice = ScarecrowCaptureNotice(.captureFailed(message: "Saved gap details could not be restored: \(error.localizedDescription)")) }
                audioSampleFrameCount = recoveredRecorder.currentAudioSampleFrame
                audioOwnershipUnproven = false
                captureState = .recording
                scheduleElapsedTicker()
                observeSpeechEngine(recoveredRecorder)
            case .finalize:
                _ = try ScarecrowSpeechEngine.recoverIncompleteCapture(at: captureURL, action: .finalize)
                try await enrollRecoveredCapture(at: captureURL)
            case .discard:
                try enrollment.discard(captureURL)
                let discardedID = captureURL.deletingPathExtension().lastPathComponent
                    .replacingOccurrences(of: "scarecrow-", with: "", options: .anchored)
                let journal = makeCaptureJournal(
                    audioURL: captureURL, sessionID: discardedID,
                    createdAt: recoveredCaptureCreatedAt(at: captureURL))
                try journal.restore()
                try journal.cleanup()
                captureJournal = nil
                try ScarecrowCaptureTransitionJournal(url: captureURL.appendingPathExtension("continuity")).clear()
                audioOwnershipUnproven = false
                captureState = .idle
                errorMessage = nil
                canRetry = false
                updatePendingSaveCount()
                if pendingSaveCount == 0 { pendingSaveError = nil }
            }
            syncSavedLinePlaybackCaptureInterlock()
            incompleteCaptureForRecovery = nil
            recoveredRecorder = nil
            await refreshRecordings()
        } catch {
            showCaptureFailure("Could not recover the interrupted recording: \(error.localizedDescription)", retry: false)
        }
    }

    func restoreCaptureJournalPresentation(
        _ state: ScarecrowCaptureJournalState,
        preservingAnnotationDrafts: Set<ScarecrowAnnotationAction> = [],
        preservingTitleDraft: Bool = false
    ) {
        let titleDraft = recordingName
        let hasTitleDraft = preservingTitleDraft && recordingName != acceptedTitle
        let transitionEvents = acceptedCaptureEvents.filter {
            $0.kind == .lifecycle && $0.lifecycleEvent == "capture_transition"
        }
        let eventIDs = Set(state.events.map(\.id))
        acceptedCaptureEvents = state.events + transitionEvents.filter { !eventIDs.contains($0.id) }
        acceptedTitle = state.acceptedTitle
        recordingName = hasTitleDraft ? titleDraft : (state.acceptedTitle ?? "")
        acceptedDetails = state.acceptedDetails
        nextCaptureCommitSequence = state.nextCommitSequence
        appliedSpokenCommandTranscriptIDs = state.executedCommandReplayIDs
        acceptedTranscriptTexts = state.events.reduce(into: [:]) { result, event in
            guard event.kind == .transcriptSegment, let text = event.text,
                  let metadata = event.metadata,
                  let start = metadata[ScarecrowEventMetadataKey.rangeStartMilliseconds],
                  let end = metadata[ScarecrowEventMetadataKey.rangeEndMilliseconds] else { return }
            result["\(start):\(end)"] = text
        }
        if let capturedSampleFrameCount = state.capturedSampleFrameCount {
            audioSampleFrameCount = max(audioSampleFrameCount, capturedSampleFrameCount)
        }
        if !preservingAnnotationDrafts.contains(.speaker) {
            annotationSpeakerHints = state.acceptedAnnotationValues[ScarecrowAnnotationAction.speaker.rawValue] ?? ""
        }
        if !preservingAnnotationDrafts.contains(.context) {
            annotationContext = state.acceptedAnnotationValues[ScarecrowAnnotationAction.context.rawValue] ?? ""
        }
        if !preservingAnnotationDrafts.contains(.task) {
            annotationTasks = state.acceptedAnnotationValues[ScarecrowAnnotationAction.task.rawValue] ?? ""
        }
        if !preservingAnnotationDrafts.contains(.note) {
            annotationNotes = state.acceptedAnnotationValues[ScarecrowAnnotationAction.note.rawValue] ?? ""
        }
        acceptedAnnotationValues = Dictionary(uniqueKeysWithValues: ScarecrowAnnotationAction.allCases.compactMap { action in
            state.acceptedAnnotationValues[action.rawValue].map { (action, $0) }
        })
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
        let journalExisted = try ScarecrowCaptureJournal.load(from: captureURL) != nil
        let captureJournal = makeCaptureJournal(audioURL: captureURL, sessionID: sessionID, createdAt: createdAt)
        try captureJournal.restore()
        if !journalExisted { try captureJournal.markLegacyProvenance() }
        try captureJournal.seedExistingEvents(
            original.eventsAsset.events, title: original.displayTitle, details: original.details)
        let transitionJournal = ScarecrowCaptureTransitionJournal(url: captureURL.appendingPathExtension("continuity"))
        for transition in try transitionJournal.load() {
            try captureJournal.recordEvent(transition.asSessionEvent())
        }
        let recoveredOutcome = ScarecrowSpeechCloseOutcome(
            microphone: .stopped, audio: .durablyClosed,
            speech: .incomplete(reason: "Recovered audio has no speech finalization proof."))
        do {
            let stoppedAt = dateProvider()
            let events = try makeEventsAsset(
                startedAt: createdAt, stoppedAt: stoppedAt, closeOutcome: recoveredOutcome,
                journal: captureJournal, acceptedEvents: captureJournal.state.events)
            let finalized = try enrollment.finalize(original, outcome: recoveredOutcome, eventsAsset: events)
            updatePendingSaveCount()
            try await saveCapture(finalized)
            try transitionJournal.clear()
            captureJournalRecoveryRequiredBySession[sessionID] = nil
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
            let startedAt = dateProvider()
            let newRecorder = try recorderFactory.makeRecorder(at: url)
            let journal = makeCaptureJournal(audioURL: url, sessionID: sessionID, createdAt: startedAt)
            try journal.persist()
            do {
                try newRecorder.start()
            } catch {
                try? journal.cleanup()
                throw error
            }
            recorder = newRecorder
            recordingURL = url
            captureJournal = journal
            captureJournalIsLegacy = false
            captureJournalRecoveryRequiredBySession[sessionID] = []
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
            if let liveRecorder = newRecorder as? any ScarecrowiOSLiveAudioRecording {
                audioSampleFrameCount = liveRecorder.currentAudioSampleFrame
            }
            annotationDraftSessionID = sessionID
            invalidateDeliveryPresentation()
            captureState = .recording
            syncSavedLinePlaybackCaptureInterlock()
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
        cancelBackgroundCaptureConfirmation()
        backgroundCaptureCheckpoint = nil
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
            cancelBackgroundCaptureConfirmation()
            backgroundCaptureCheckpoint = nil
            activeSegmentStartedAt = dateProvider()
            isRecordingPaused = false
            captureNotice = nil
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
                guard let self, self.acceptsRecorderCallback(generation: generation) else { return }
                self.audioLevelMeter = peak
            }
        }
        recorder.onAdvancingFrames = { [weak self] frameCount in
            DispatchQueue.main.async {
                guard let self, self.acceptsRecorderCallback(generation: generation) else { return }
                self.audioSampleFrameCount = max(self.audioSampleFrameCount, frameCount)
            }
        }
        recorder.onModelState = { [weak self] state in
            DispatchQueue.main.async {
                guard let self, self.acceptsRecorderCallback(generation: generation) else { return }
                self.speechModelState = state
            }
        }
        recorder.onCaptureIssue = { [weak self] issue in
            DispatchQueue.main.async {
                self?.receiveCaptureIssue(issue, generation: generation)
            }
        }
        recorder.onCaptureTransition = { [weak self] transition in
            DispatchQueue.main.async {
                self?.receiveCaptureTransition(transition, generation: generation)
            }
        }
    }

    private func acceptsRecorderCallback(generation: Int) -> Bool {
        generation == captureGeneration
            && frozenCaptureGeneration != generation
            && captureState == .recording
    }

    private func receiveCaptureTransition(_ transition: ScarecrowCaptureTransitionRecord, generation: Int) {
        guard generation == captureGeneration, frozenCaptureGeneration != generation,
              captureState == .recording || isRecordingPaused else { return }
        appendCaptureTransition(transition)
        if !acceptedCaptureEvents.contains(where: { $0.id == transition.id }) {
            acceptedCaptureEvents.append(transition.asSessionEvent())
        }
        if transition.kind == .interruption {
            switch transition.phase {
            case .began:
                markMicrophonePaused(at: transition.timestamp)
            case .ended:
                markMicrophoneResumed(at: transition.timestamp)
            case .routeChanged:
                break
            }
        }
    }

    private func receiveCaptureIssue(_ issue: ScarecrowSpeechCaptureIssue, generation: Int) {
        guard generation == captureGeneration, frozenCaptureGeneration != generation,
              captureState == .recording else { return }
        let notice = ScarecrowCaptureNotice(issue)
        if case .captureResumed = issue {
            markMicrophoneResumed(at: dateProvider())
            return
        }
        switch issue {
        case .captureInterrupted, .resumeRequired:
            markMicrophonePaused(at: dateProvider())
        case .captureFailed:
            break
        case .transcriptionUnavailable, .audioDropped, .captureResumed, .transitionJournalFailed:
            break
        }
        if let current = captureNotice, current.rank >= notice.rank { return }
        captureNotice = notice
    }

    private func markMicrophonePaused(at date: Date) {
        guard !isRecordingPaused else { return }
        cancelBackgroundCaptureConfirmation()
        backgroundCaptureCheckpoint = nil
        accumulatedActiveSeconds = activeElapsedSeconds(at: date)
        activeSegmentStartedAt = nil
        elapsedSeconds = accumulatedActiveSeconds
        isRecordingPaused = true
        elapsedTickerTask?.cancel()
        elapsedTickerTask = nil
    }

    private func markMicrophoneResumed(at date: Date) {
        guard isRecordingPaused else { return }
        cancelBackgroundCaptureConfirmation()
        activeSegmentStartedAt = date
        isRecordingPaused = false
        backgroundCaptureCheckpoint = nil
        captureNotice = nil
        scheduleElapsedTicker()
    }

    func mergeDurableCaptureTransitions(from recordingURL: URL) throws {
        let journal = ScarecrowCaptureTransitionJournal(url: recordingURL.appendingPathExtension("continuity"))
        var knownIDs = Set(acceptedCaptureEvents.map(\.id))
        for transition in try journal.load() {
            appendCaptureTransition(transition)
            let event = transition.asSessionEvent()
            try captureJournal?.recordEvent(event)
            guard knownIDs.insert(event.id).inserted else { continue }
            acceptedCaptureEvents.append(event)
        }
    }

    private func appendCaptureTransition(_ transition: ScarecrowCaptureTransitionRecord) {
        guard !captureTransitionRecords.contains(where: { $0.id == transition.id }) else { return }
        captureTransitionRecords.append(transition)
        captureTransitionRecords.sort {
            if $0.timestamp != $1.timestamp { return $0.timestamp < $1.timestamp }
            return $0.id < $1.id
        }
    }

    private func cancelBackgroundCaptureConfirmation() {
        backgroundCaptureConfirmationTask?.cancel()
        backgroundCaptureConfirmationTask = nil
    }
}

extension ScarecrowiOSViewModel {
    public func handleSceneBecameActive() {
        handleSceneBecameActive(at: dateProvider())
    }

    public func handleSceneDidEnterBackground() {
        cancelBackgroundCaptureConfirmation()
        backgroundCaptureCheckpoint = nil
        guard captureState == .recording, !isRecordingPaused,
              let liveRecorder = recorder as? any ScarecrowiOSLiveAudioRecording else { return }
        backgroundCaptureCheckpoint = BackgroundCaptureCheckpoint(
            date: dateProvider(),
            sampleFrame: liveRecorder.currentAudioSampleFrame,
            recorderID: ObjectIdentifier(liveRecorder),
            generation: captureGeneration)
    }

    func handleSceneBecameActive(at date: Date) {
        if (captureState == .recording || isRecordingPaused), let recordingURL {
            do {
                try mergeDurableCaptureTransitions(from: recordingURL)
            } catch {
                let notice = ScarecrowCaptureNotice(
                    .transitionJournalFailed(message: "Saved capture changes could not be restored: \(error.localizedDescription)"))
                if captureNotice == nil || (captureNotice?.rank ?? 0) < notice.rank {
                    captureNotice = notice
                }
            }
        }
        guard captureState == .recording,
              let liveRecorder = recorder as? any ScarecrowiOSLiveAudioRecording else {
            backgroundCaptureCheckpoint = nil
            cancelBackgroundCaptureConfirmation()
            return
        }
        let currentFrame = liveRecorder.currentAudioSampleFrame
        audioSampleFrameCount = max(audioSampleFrameCount, currentFrame)
        guard let checkpoint = backgroundCaptureCheckpoint else { return }
        backgroundCaptureCheckpoint = nil
        guard !isRecordingPaused,
              checkpoint.generation == captureGeneration,
              checkpoint.recorderID == ObjectIdentifier(liveRecorder),
              currentFrame >= checkpoint.sampleFrame,
              date.timeIntervalSince(checkpoint.date) >= Self.minimumBackgroundCaptureCheckInterval,
              let lastWriterProgressAt = liveRecorder.lastAudioProgressAt,
              date.timeIntervalSince(lastWriterProgressAt) >= Self.staleWriterProgressThreshold else { return }

        cancelBackgroundCaptureConfirmation()
        let generation = captureGeneration
        let recorderID = ObjectIdentifier(liveRecorder)
        backgroundCaptureConfirmationTask = Task { @MainActor [weak self] in
            do {
                try await Task.sleep(nanoseconds: Self.foregroundCaptureConfirmationNanoseconds)
            } catch {
                return
            }
            guard let self,
                  self.acceptsRecorderCallback(generation: generation),
                  !self.isRecordingPaused,
                  let currentRecorder = self.recorder as? any ScarecrowiOSLiveAudioRecording,
                  ObjectIdentifier(currentRecorder) == recorderID,
                  currentRecorder.currentAudioSampleFrame == currentFrame,
                  currentRecorder.lastAudioProgressAt == lastWriterProgressAt,
                  self.dateProvider().timeIntervalSince(lastWriterProgressAt)
                    >= Self.staleWriterProgressThreshold else { return }
            self.backgroundCaptureConfirmationTask = nil
            currentRecorder.markBackgroundCaptureStalled(since: lastWriterProgressAt)
        }
    }

    public func refreshForNewCapture() {
        captureState = .idle
        deliveryState = .idle
        progress = nil
        errorMessage = nil
        canRetry = false
    }
}
