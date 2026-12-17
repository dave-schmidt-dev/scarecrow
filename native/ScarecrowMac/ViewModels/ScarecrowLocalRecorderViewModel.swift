import AppKit
import AVFAudio
import Combine
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

@MainActor
public final class ScarecrowLocalRecorderViewModel: ObservableObject {
    @Published public internal(set) var connectionState: ScarecrowBridgeConnectionState = .disconnected {
        didSet {
            if connectionState != .connected {
                resetTranscriptFormat(clearCache: false)
                agendaConnectionLost()
            }
            if oldValue != connectionState { priorContextConnectionChanged() }
        }
    }
    @Published public internal(set) var runtimeState: ScarecrowBridgeRuntimeState = .idle {
        didSet {
            captureTranscriptMemo = nil
            if let text = ScarecrowRecordingAnnouncement.runtime(from: oldValue, to: runtimeState) {
                announce(text)
            }
            if runtimeState == .recording, oldValue != .recording, oldValue != .paused {
                recordingStartedForAgendaNotice()
            }
        }
    }
    /// Speaks a recorder state change or error to VoiceOver. Tests replace it to record calls.
    var announce: (String) -> Void = { ScarecrowMacAccessibilityAnnouncer.post($0) }
    @Published public internal(set) var status = "Preparing local recorder"
    @Published public internal(set) var transcriptLines: [ScarecrowTranscriptLine] = []
    /// Monotonically advances for every appended line, including when bounded
    /// retention trims an older line and leaves `transcriptLines.count` flat.
    @Published public internal(set) var transcriptAppendRevision = 0
    /// The transcript table's rows, maintained incrementally as lines arrive
    /// rather than rebuilt from `transcriptLines` on every SwiftUI body pass
    /// (which, before this, meant every `micLevel`/`systemLevel` meter tick
    /// re-bucketed the whole session).
    @Published public internal(set) var transcriptRows: [ScarecrowTranscriptBucket] = []
    /// Timestamp of the latest transcript event from the bridge, used for
    /// delivery latency diagnostics. Content-free and nil outside an active transcript arrival.
    public internal(set) var latestTranscriptEventTimestamp: Date?
    /// Earliest unobserved transcript event timestamp since last observation or session reset.
    public internal(set) var earliestUnobservedTranscriptTimestamp: Date?
    /// Latest unobserved transcript event timestamp since last observation or session reset.
    public internal(set) var latestUnobservedTranscriptTimestamp: Date?
    var hasPendingTranscriptEvents = false
    var lastObservedTranscriptAppendRevision = 0
    /// Wall-clock instant the current recording started, used to label the
    /// transcript's time column. Nil outside a session.
    @Published public internal(set) var sessionStart: Date?
    public let telemetry: ScarecrowMacCaptureTelemetry
    public var micLevel: Double { telemetry.micLevel }
    public var systemLevel: Double { telemetry.systemLevel }
    public var elapsed: Double { telemetry.elapsed }
    public var wordCount: Int { telemetry.wordCount }
    @Published public internal(set) var pendingDecision: ScarecrowBridgeDecisionRequest?
    @Published public internal(set) var errorMessage: String? {
        didSet {
            recorderCommandFailure = nil
            if !isSettingRecorderNotice { recorderNotice = nil }
            if errorMessage != oldValue,
               recorderNotice?.kind != .agendaWrapUp,
               let text = ScarecrowRecordingAnnouncement.error(errorMessage) {
                announce(text)
            }
        }
    }
    @Published public internal(set) var recorderNotice: ScarecrowRecorderNotice?
    var isSettingRecorderNotice = false
    var recorderCommandFailure: ScarecrowRecorderCommandFailure?
    @Published public internal(set) var legacyRecoveryNotice: ScarecrowLegacyRecoveryNotice?

    func setRecorderNotice(_ notice: ScarecrowRecorderNotice?) {
        recorderNotice = notice
        isSettingRecorderNotice = true
        errorMessage = notice?.message
        isSettingRecorderNotice = false
    }

    func clearRecorderNotice(matching notice: ScarecrowRecorderNotice) {
        guard recorderNotice == notice else { return }
        setRecorderNotice(nil)
    }

    func clearRecorderNotice(kind: ScarecrowRecorderNotice.Kind) {
        guard recorderNotice?.kind == kind else { return }
        setRecorderNotice(nil)
    }
    /// Admission is pending before the runtime can publish Processing.
    @Published public internal(set) var isCheckingLegacyRecording = false
    let audioRepairs = PassthroughSubject<ScarecrowBridgeEvent, Never>()
    @Published public internal(set) var pipelineFinishedRevision = 0
    /// The last finished recording's address, set before `pipelineFinishedRevision` moves.
    /// Session resets leave it alone; the next finish overwrites it and the next Start clears it.
    @Published public internal(set) var finishedRecordingAddress: String?
    @Published public internal(set) var reviewTimedOut = false
    /// Generated context from the expired request, separate from the owner's unsent edits.
    @Published public internal(set) var reviewTimedOutSummary: String?
    @Published public internal(set) var annotationNotice: String? {
        didSet { annotationNoticeClearTask?.cancel() }
    }
    /// How long a success notice stays before clearing itself. Injectable for tests.
    var annotationNoticeClearDelay: Duration = .seconds(6)
    var annotationNoticeClearTask: Task<Void, Never>?
    @Published public internal(set) var annotationNoticeIsError = false
    @Published public internal(set) var isAnnotationMutationInFlight = false
    /// Short self-dismissing messages, shown over the live transcript.
    public let toasts = ScarecrowToastCenter()
    /// Names (by `ScarecrowParticipantRows.identity`) with a one-click add under way.
    var quickAddInFlight: Set<String> = []
    @Published public internal(set) var annotationMutationLabel: String?
    /// Annotations saved since this session started, oldest first.
    @Published public internal(set) var savedAnnotations: [ScarecrowMacSavedAnnotation] = [] {
        didSet { captureTimelineRevision &+= 1 }
    }
    /// Local session counter, bumped at every session boundary. A snapshot
    /// reply is adopted only if no boundary happened between the request and
    /// the reply — otherwise a reply about the PREVIOUS session would repaint
    /// the new one's (empty) list with the old one's annotations.
    var annotationEpoch = 0
    var requestedAnnotationEpoch: Int?
    /// Highest revision already applied, so a snapshot that raced past a newer
    /// edit is discarded instead of overwriting it.
    var appliedAnnotationRevision = 0
    var annotationSessionID: String? { didSet { captureTranscriptMemo = nil; enrichmentCaptureChanged() } }
    /// Start owns a short lifecycle lease while its response is pending. The
    /// recorder refuses read queries during that lease, so refreshes observed
    /// on capabilities/state events are deferred until start completes.
    var startLifecycleLeaseActive = false
    /// Automatic annotation and input inventory reads share the recorder's
    /// single command slot. Keep one ordered reader and coalesce requests by
    /// session epoch so reconnect/start events cannot race each other.
    var automaticMetadataRefreshTask: Task<Void, Never>?
    /// True only while the automatic reader owns the recorder command slot.
    /// Start waits for this bounded bridge response, but never for a queued
    /// refresh or the reader's retry backoff.
    var automaticMetadataCommandInFlight = false
    var pendingAutomaticAnnotationEpoch: Int?
    var pendingAutomaticInputEpoch: Int?
    var requestedAutomaticAnnotationEpoch: Int?
    var requestedAutomaticInputEpoch: Int?
    /// True once the recorder has sent its own session start. From then on the
    /// locally derived anchor is never used, so a pause cannot move it.
    var hasAuthoritativeSessionStart = false
    @Published public internal(set) var isRetrying = false
    /// A live capture lost its connected recorder before an explicit terminal
    /// lifecycle event. Its visible telemetry stays available until the owner
    /// starts another capture or explicitly stops/discards it.
    @Published public internal(set) var recorderSessionInterrupted = false
    @Published public internal(set) var capabilities: Set<String> = []
    let priorContextService: ScarecrowBridgePriorContextService
    let priorContextModel: ScarecrowPriorContextModel
    var priorContextCapabilitiesConfirmed = false
    @Published public internal(set) var inputDevices: [ScarecrowBridgeInputDevice] = []
    @Published public internal(set) var selectedInputID: Int?
    @Published public internal(set) var hasLoadedInputDevices = false

    /// The text shown by the input menu always identifies the recorder's
    /// selected microphone. Before the recorder has returned its inventory,
    /// avoid guessing from a system-default device.
    public var activeInputLabel: String {
        guard connectionState == .connected else { return "Active mic: Unavailable" }
        guard hasLoadedInputDevices else { return "Active mic: Loading…" }
        guard !inputDevices.isEmpty else { return "Active mic: No microphone available" }
        guard let selectedInputID else { return "Active mic: No active microphone" }
        guard let device = inputDevices.first(where: { $0.id == selectedInputID }) else {
            return "Active mic: Device unavailable"
        }
        return "Active mic: \(device.name)"
    }
    @Published public internal(set) var micMuted = false
    @Published public internal(set) var systemMuted = false
    @Published public internal(set) var micGain = "normal"
    @Published public internal(set) var systemGain = "normal"
    @Published public internal(set) var processingProgress: String?
    /// The Process run in step order. Decisions and the run's end leave it alone so the
    /// outcome stays readable; only the next recording's start clears it.
    @Published public internal(set) var processingSteps: [ScarecrowProcessingStep] = []
    /// The folder a failed Process run left behind, for its "Open in Recordings" action.
    @Published public internal(set) var failedRecordingAddress: String?
    /// The allowlisted failure behind a degraded connection; nil while connected or connecting.
    @Published public internal(set) var degradedFailureKind: ScarecrowBridgeFailureKind?
    /// Set when a Start was refused microphone access; cleared by Dismiss or a granted request.
    @Published public internal(set) var showsMicrophoneDeniedNotice = false
    @Published public internal(set) var isRequestingMicrophonePermission = false
    @Published public internal(set) var isStarting = false
    @Published public internal(set) var isPausing = false
    @Published public internal(set) var microphonePermissionState: ScarecrowMacMicrophonePermissionState
    /// The review answer on its way or acknowledged, until the next round or the run's end;
    /// nil while the owner can act on the page.
    @Published public internal(set) var reviewSubmission: ScarecrowReviewAnswer.Action?
    @Published public internal(set) var pendingProcessingControl: String?
    @Published public var speakerRecallNotice: String?
    /// Whether the live transcript should auto-scroll to new lines. True by
    /// default; false once the owner has scrolled up to read history, so a
    /// new line arriving mid-recording does not yank them back to the bottom.
    @Published public internal(set) var isFollowingTranscript = true

    @Published public var sessionName = ""
    /// Saved defaults applied only to a new recording started from Capture.
    @Published public internal(set) var defaultMicSpeakers: [String] = []
    @Published public internal(set) var defaultMicSpeakerIdentity: String?
    @Published public internal(set) var defaultMeetingType: ScarecrowMeetingType = .general
    /// A per-recording choice staged before Start; nil means use the saved default.
    @Published public internal(set) var stagedMeetingType: ScarecrowMeetingType?
    /// The type snapshotted by this VM's explicit fresh Start, never inferred from new defaults.
    @Published public internal(set) var recordingMeetingType: ScarecrowMeetingType?
    @Published public var contextText = ""
    /// Background saved while waiting, held in memory for the next recording only.
    @Published public internal(set) var stagedContext: String?
    var precallContextFlushFailed = false
    @Published public var taskText = ""
    @Published public var speakerHints = ""
    /// Participants typed before Record. Sent once when the first recording state arrives.
    @Published public internal(set) var stagedParticipants: String?
    /// Distinguishes no staged choice from an explicitly saved empty list for this recording.
    var participantsWereExplicitlyStaged = false
    /// The recorder reported more participants than a roster can hold, so speakers stay open-set.
    @Published public internal(set) var participantsOverLimit = false
    /// The Participants were saved but the recorder could not switch speaker labels to the list.
    @Published public internal(set) var participantsRosterUnavailable = false
    var participantsFlushInFlight = false
    var participantsFlushFailed = false
    var speakersMutationAwaitingReply = false
    @Published public var noteText = ""
    @Published public var decisionText = ""
    /// The owner's unsent review answer, tied to its request id (see `ScarecrowReviewDraft`).
    @Published public var reviewDraft: ScarecrowReviewDraft?

    /// The Capture screen's audio controls. Their members are forwarded in `+AudioControls`, and the
    /// model's change notifications are relayed into this object's, so views observing only this
    /// model redraw.
    let captureControls = ScarecrowCaptureControlsModel()
    private var captureControlsRelay: AnyCancellable?

    /// Ordered live projection mirrors by stable recording id (`recording_live` stream).
    @Published public internal(set) var liveMirrors: [String: ScarecrowLiveMirror] = [:] {
        didSet {
            guard !liveMirrorWriteIsQuiet else { return }
            liveMirrorsRevision &+= 1
            captureTranscriptMemo = nil
        }
    }
    /// Bumped by every mirror change, so a view can follow changes without comparing entries.
    public private(set) var liveMirrorsRevision = 0
    /// Set while `applyLive` moves a mirror out and back without changing it.
    var liveMirrorWriteIsQuiet = false
    /// Turns and run breaks derived from the live mirror, speaker snapshot and punctuation
    /// cache; every one of those inputs clears it (see `captureSpeakerTurns`).
    var captureTranscriptMemo: (turns: [ScarecrowSpeakerTurn]?, breaks: Set<String>)? {
        didSet { if captureTranscriptMemo == nil { captureTimelineRevision &+= 1 } }
    }
    /// Bumped whenever the Capture timeline's inputs change (the memo above or the saved
    /// annotations), so the pane rebuilds only then, not on every unrelated model change.
    private(set) var captureTimelineRevision = 0
    /// Memo rebuilds, observable by tests.
    var captureTranscriptBuildCount = 0
    @Published public internal(set) var liveNotice: String?
    var liveResyncInFlight: Set<String> = []
    /// Recording ids for which a document re-read was requested (observable by tests).
    var liveResyncRequestLog: [String] = []
    /// Latest live speaker journal snapshot for the active session.
    @Published public internal(set) var liveSpeakers: ScarecrowLiveSpeakers? {
        didSet { captureTranscriptMemo = nil }
    }
    /// Latest live summary revision for the active session.
    @Published public internal(set) var liveSummary: ScarecrowLiveSummary?
    /// Active or staged live agenda state for the capture screen.
    @Published public internal(set) var agenda: ScarecrowAgendaState?
    /// Owner-facing agenda notice (for example, unreadable file or stale conflict).
    @Published public internal(set) var agendaNotice: String?
    /// Pre-Start agenda persisted in `agenda-staged.json` until Start acknowledges it.
    @Published public internal(set) var stagedAgenda: ScarecrowAgendaDocument?
    /// Most recently removed item, available for single-level undo.
    @Published public internal(set) var removedAgendaItem: ScarecrowRemovedAgendaItem?
    /// Warning copy shown at the top of the Agenda pane and on the collapsed rail while an undismissed wrap-up reason has uncovered priority items.
    @Published public internal(set) var agendaWrapUpWarning: String?
    /// True while Capture's Agenda pane is visible on screen (column composed, not rail, Agenda selected).
    @Published public var isAgendaPaneVisible = false {
        didSet {
            if oldValue != isAgendaPaneVisible {
                agendaPaneVisibilityChanged()
            }
        }
    }
    var notifiedAgendaReasons: Set<ScarecrowAgendaWrapUpKey> = []
    var dismissedAgendaReasons: Set<ScarecrowAgendaWrapUpKey> = []
    var hasRequestedAgendaNotificationAuthorization = false
    let agendaNotifier: any ScarecrowAgendaNotifying
    let agendaStagingDirectory: URL?
    var agendaBusyRetryDelay: Duration = .milliseconds(150)
    var agendaEpoch = 0
    var agendaServerState: ScarecrowAgendaState?
    var pendingAgendaMutations: [ScarecrowAgendaMutation] = []
    var agendaMutationTask: Task<Void, Never>?
    var stagedAgendaFlushInFlight = false
    var stagedAgendaFlushFailed = false
    var agendaSnapshotRequestedSession: String?
    var isAwaitingStaleAgendaSnapshot = false
    var staleAgendaSnapshotCandidate: ScarecrowAgendaState?
    /// Op id of the last human speaker edit; the target of Undo.
    @Published public internal(set) var lastHumanOpID: String?
    /// Lines removed this session that can still be restored, oldest first. Cleared when the
    /// session changes; a line leaves it as soon as a snapshot no longer lists it as excluded.
    @Published public internal(set) var removedLines: [ScarecrowRemovedLine] = []
    /// How long the removed-line notice stays after the latest removal. Injectable for tests.
    var removedLinesClearDelay: Duration = .seconds(15)
    var removedLinesClearTask: Task<Void, Never>?
    /// Entry ids whose `exclude` is in flight, so a double click sends one op.
    var removingEntryIDs: Set<String> = []
    /// Session whose snapshot was already requested, so a failing request is not repeated per delta.
    var speakerSnapshotRequestedSession: String?
    /// Session whose summary snapshot was already requested, so a failing request is not repeated per delta.
    var liveSummarySnapshotRequestedSession: String?
    var liveSummaryAssembly = ScarecrowLiveSummaryAssembly()
    var liveSummaryPendingActivity: ScarecrowLiveSummary?
    var liveSummaryPendingUpdatedAt: Date?
    var liveSummaryAssemblyTimeout: Task<Void, Never>?
    var liveSummaryRecoveryTask: Task<Void, Never>?
    var liveSummaryRecoveryKey: String?
    var liveSummaryRecoveryAttempts = 0
    @Published var transcriptFormatCache: [String: ScarecrowTranscriptFormat.Window] = [:] {
        didSet { captureTranscriptMemo = nil }
    }
    @Published var transcriptFormatWarnings: [String] = []
    @Published var transcriptFormatHasGap = false
    var transcriptFormatSession: String? { didSet { captureTranscriptMemo = nil } }
    var transcriptFormatSequence = 0
    var transcriptFormatRecoveryTask: Task<Void, Never>?
    var transcriptFormatRecoveryAttempts = 0



    let references = ScarecrowEnrichmentModel()
    let enrichmentConfiguration = ScarecrowEnrichmentConfigurationModel()

    let bridge: any ScarecrowBridgeServing
    let microphonePermission: any ScarecrowMacMicrophonePermissionProviding
    let recordingDefaultsStore: ScarecrowRecordingDefaults

    public var nextMeetingType: ScarecrowMeetingType {
        stagedMeetingType ?? defaultMeetingType
    }

    public init(
        bridge: any ScarecrowBridgeServing,
        microphonePermission: any ScarecrowMacMicrophonePermissionProviding = LiveScarecrowMacMicrophonePermissionProvider(),
        telemetry: ScarecrowMacCaptureTelemetry = ScarecrowMacCaptureTelemetry(),
        recordingDefaults: UserDefaults? = nil,
        agendaStagingDirectory: URL? = ScarecrowLocalRecorderViewModel.defaultAgendaStagingDirectory(),
        agendaNotifier: (any ScarecrowAgendaNotifying)? = nil
    ) {
        self.bridge = bridge
        self.agendaStagingDirectory = agendaStagingDirectory
        self.agendaNotifier = agendaNotifier ?? ScarecrowLocalRecorderViewModel.defaultAgendaNotifier()
        let priorContextService = ScarecrowBridgePriorContextService(bridge: bridge)
        self.priorContextService = priorContextService
        self.priorContextModel = ScarecrowPriorContextModel(service: priorContextService, isSupported: false)
        self.microphonePermission = microphonePermission
        self.telemetry = telemetry
        let recordingDefaultsStore = ScarecrowRecordingDefaults(defaults: recordingDefaults)
        self.recordingDefaultsStore = recordingDefaultsStore
        _defaultMicSpeakers = Published(initialValue: recordingDefaultsStore.micSpeakers)
        _defaultMicSpeakerIdentity = Published(initialValue: recordingDefaultsStore.micSpeakerDefaultIdentity)
        _defaultMeetingType = Published(initialValue: recordingDefaultsStore.meetingType)
        microphonePermissionState = microphonePermission.recordingPermission
        captureControls.host = self
        captureControlsRelay = captureControls.objectWillChange.sink { [weak self] _ in self?.objectWillChange.send() }
        bridge.onConnectionState = { [weak self] state in self?.apply(connection: state) }
        bridge.onEvent = { [weak self] event in self?.apply(event: event) }
        configureEnrichment()
        loadStagedAgendaFromDisk()
    }

    /// Persists the default mic group. Invalid rosters leave both storage and the current value
    /// untouched so the Settings editor can keep its draft and show the validation error.
    public func saveDefaultMicSpeakers(_ names: [String]) throws {
        try recordingDefaultsStore.saveMicSpeakers(names)
        defaultMicSpeakers = recordingDefaultsStore.micSpeakers
    }

    /// Persists the identity used as a new recording's microphone source fallback.
    public func saveDefaultMicSpeakerIdentity(_ name: String?) throws {
        try recordingDefaultsStore.saveMicSpeakerDefaultIdentity(name)
        defaultMicSpeakerIdentity = recordingDefaultsStore.micSpeakerDefaultIdentity
    }

    /// Persists the meeting type for future explicit starts.
    public func setDefaultMeetingType(_ type: ScarecrowMeetingType) {
        recordingDefaultsStore.saveMeetingType(type)
        defaultMeetingType = type
    }

}
