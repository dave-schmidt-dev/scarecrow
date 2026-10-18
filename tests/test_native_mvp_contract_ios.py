"""
iOS recording library, idle-capture guide, outbox, local display-name draft, spoken
annotations, and off-main-actor audio drain/tap wiring.
"""

from tests._native_mvp_contract_support import (
    DESIGN,
    IOS_APP,
    IOS_AUDIO_WORKER,
    IOS_NEARBY_SENDER,
    IOS_SPEECH_ENGINE,
    ROOT,
)

IOS_CAPTURE_ACTION_POLICY = (
    ROOT / "native" / "ScarecrowiOS" / "ScarecrowCaptureActionPolicy.swift"
)


IOS_RECORDING_LIBRARY = (
    ROOT / "native" / "ScarecrowiOS" / "ScarecrowRecordingLibrary.swift"
)
IOS_RECORDING_LIBRARY_RECORD = (
    ROOT / "native" / "ScarecrowiOS" / "ScarecrowRecordingLibraryRecord.swift"
)
IOS_SHARE_EXPORTER = ROOT / "native" / "ScarecrowiOS" / "ScarecrowShareExporter.swift"
IOS_OUTBOX = ROOT / "native" / "ScarecrowiOS" / "ScarecrowOutbox.swift"


def test_ios_recording_library_is_durable_and_independent_from_staging() -> None:
    library = (
        IOS_RECORDING_LIBRARY.read_text() + IOS_RECORDING_LIBRARY_RECORD.read_text()
    )
    outbox = IOS_OUTBOX.read_text()
    app = IOS_APP.read_text()
    exporter = IOS_SHARE_EXPORTER.read_text()

    assert "public actor ScarecrowRecordingLibrary" in library
    assert "public let sessionID: String" in library
    assert "public var displayTitle: String?" in library
    assert "public var details: String?" in library
    assert "hasVerifiedIPhoneAsset" in library
    assert "hasVerifiedMacAsset" in library
    assert "ScarecrowRecordingResolver" in library
    for badge in (
        "case iPhone",
        'case mac = "Mac"',
        'case both = "Both"',
        'case readyToSend = "Ready to send"',
        'case sending = "Sending"',
        'case waitingForMac = "Waiting for Mac"',
        'case onMac = "On Mac"',
        'case needsRetry = "Needs retry"',
    ):
        assert badge in library

    commit = outbox.index("commitLocalRecording")
    stage = outbox.index("let packageDir = outboxDirectory")
    assert commit < stage, "library asset must commit before transport staging"
    acknowledge = outbox.index("acknowledgeMacPresence")
    purge = outbox.index("try purgePackageFiles", acknowledge)
    assert acknowledge < purge, (
        "library acknowledgement must commit before staging purge"
    )
    assert "migrateOutboxJournal" in library
    assert 'case awaitingReceipt = "awaiting_receipt"' in library
    assert 'guard record.audioFileName == "audio.wav"' in library
    assert "case .published: return .awaitingReceipt" in library
    assert "Data(contentsOf: sourceURL" in exporter
    assert "UIActivityViewController" in app
    assert ".contextMenu {" in app
    for action in (
        'Button("Rename"',
        'Button("Edit Details"',
        'Button("Share Audio"',
        'Button("Send to Mac"',
        'Button("Retry to Mac"',
    ):
        assert action in app
    assert "func delete" not in library


def test_ios_recording_has_no_hidden_cap_and_compact_editors_are_informative() -> None:
    app = IOS_APP.read_text()
    tests = (
        ROOT / "native" / "ScarecrowiOSTests" / "ScarecrowiOSTests.swift"
    ).read_text()

    for removed_cap in (
        "maximumRecordingSeconds",
        "scheduleHardStop",
        "hardStopTask",
        "hardStopNowForTesting",
    ):
        assert removed_cap not in app
    assert "testRecordingRemainsActiveBeyondThirtySeconds" in tests
    assert (
        "testExplicitStopAfterThirtySecondsCompletesUploadWithoutCancellation" in tests
    )
    assert "testElapsedTimeExcludesPauseAndResumesFromAccumulatedDuration" in tests
    assert "private var activeSegmentStartedAt: Date?" in app
    assert "private var accumulatedActiveSeconds: TimeInterval = 0" in app
    assert "private func activeElapsedSeconds(at date: Date)" in app

    annotation_row = app[
        app.index("private var annotationActionRow") : app.index(
            "private func annotationEditor"
        )
    ]
    assert ".labelStyle(.iconOnly)" not in annotation_row
    assert "Image(systemName: action.symbolName)" in annotation_row
    assert "Text(action.title)" in annotation_row
    assert ".frame(height: ScarecrowDesign.Metrics.minimumHitTarget)" in annotation_row

    metadata_editor = app[
        app.index("private func recordingMetadataEditor") : app.index(
            "var settingsScreen"
        )
    ]
    for required_copy in (
        'Section("Selected recording")',
        'Section("Details")',
        'Text("Add context, topics, or follow-up notes for this recording.")',
        'Button("Cancel")',
        'Button("Save")',
    ):
        assert required_copy in metadata_editor
    assert "recording.displayTitle" in metadata_editor
    assert "recording.createdAt.formatted" in metadata_editor
    assert "recording.location.rawValue" in metadata_editor
    selected_context = metadata_editor[
        metadata_editor.index('Section("Selected recording")') : metadata_editor.index(
            'Section("Details")'
        )
    ]
    assert "recording.sessionID" not in selected_context


def test_ios_idle_capture_guide_contract() -> None:
    app = IOS_APP.read_text()

    capture_root = app[
        app.index("private func rootView(for destination:") : app.index(
            "private var captureRail"
        )
    ]
    assert "if Self.showsIdleCaptureGuide(for: model.captureState)" in capture_root
    assert "idleCaptureGuide" in capture_root
    assert ".frame(maxWidth: .infinity, maxHeight: .infinity)" in capture_root

    idle_guide = app[
        app.index("private var idleCaptureGuide") : app.index(
            "private var audioMeterDisplay"
        )
    ]
    assert 'Text("Ready when you are.")' in idle_guide
    assert 'Text("Tap Start to begin a recording.")' in idle_guide
    assert (
        'Text("Use Speakers, Context, Tasks, and Notes to keep key details '
        'with the recording.")' in idle_guide
    )
    assert "GeometryReader { geometry in" in idle_guide
    assert "geometry.size.width * 0.16" in idle_guide
    assert "@ScaledMetric(relativeTo: .largeTitle)" in app
    assert "ScarecrowSessionCard" not in idle_guide
    assert ".foregroundStyle(Color.scarecrowTextMuted)" in idle_guide
    assert '"scarecrow.idleCaptureGuide"' in idle_guide

    design = DESIGN.read_text()
    assert "idleCaptureControlDiameter: Double = 152.0" in design
    assert "recordingCaptureControlDiameter: Double = 72.0" in design
    assert "public let isExpanded: Bool" in design
    assert "isExpanded && !isRecording" in design
    assert ".animation(" not in design

    action = app[
        app.index("private func primaryCaptureAction()") : app.index(
            "private var accessCard"
        )
    ]
    assert IOS_CAPTURE_ACTION_POLICY.exists()
    # SwiftUI completion must forward the same attempt identity to the policy.
    assert "handleStartPolicy(.animationCompleted(attempt: attempt))" in action

    sender = IOS_NEARBY_SENDER.read_text()
    connecting = sender.index('message: "Connecting to the paired Mac"')
    ready = sender.index(
        "try await ready(connection, expiresAt: expiresAt)", connecting
    )
    verifying = sender.index('message: "Verifying the paired Mac"', ready)
    hello = sender.index(
        "let localNonce = try ScarecrowSecureRandom.data(count: 32)", verifying
    )
    assert connecting < ready < verifying < hello
    assert "ScarecrowLog.shared.notice(" in sender
    assert "ScarecrowLog.shared.warning(" in sender
    assert "ScarecrowLogCategory.outbox" in sender
    assert "import OSLog" not in sender
    assert "Logger(" not in sender
    assert "boundary=connection_ready outcome=succeeded elapsed_ms=" in sender
    assert "boundary=authenticated_hello outcome=succeeded elapsed_ms=" in sender

    outbox = IOS_OUTBOX.read_text()
    fallback = outbox.index('message: "Direct transfer unavailable; using iCloud"')
    cloud_fallback = outbox.index(
        "return try await publishCloudKit("
        "sessionID: sessionID, onProgress: fallbackProgress)",
        fallback,
    )
    assert fallback < cloud_fallback
    assert "ScarecrowLog.shared.warning(" in outbox
    assert "ScarecrowLogCategory.outbox" in outbox
    assert "import OSLog" not in outbox
    assert "Logger(" not in outbox
    assert "boundary=direct_fallback outcome=started elapsed_ms=" in outbox

    # An unreachable Mac is expected and recovered, so its boundary records must
    # not be fault-level. Pin the severity of each boundary call rather than
    # banning error logging from these files outright.
    for source, boundary in (
        (sender, "boundary=connection_ready outcome=failed"),
        (sender, "boundary=authenticated_hello outcome=failed"),
        (outbox, "boundary=direct_fallback outcome=started"),
    ):
        call = source.rindex("ScarecrowLog.shared.", 0, source.index(boundary))
        assert source.startswith("ScarecrowLog.shared.warning(", call)


def test_ios_outbox_fences_retained_direct_progress_and_counts_attempts_safely() -> (
    None
):
    """The direct-to-CloudKit hand-off must reject stale direct callbacks."""
    outbox = IOS_OUTBOX.read_text()
    delivery = (
        ROOT / "native" / "ScarecrowiOS" / "ScarecrowNearbyDelivery.swift"
    ).read_text()
    tests = (
        ROOT / "native" / "ScarecrowiOSTests" / "ScarecrowOutboxTests.swift"
    ).read_text()

    assert "private var acceptsDirectProgress = true" in delivery
    assert "func observeAndForwardIfActive(" in delivery
    assert "func beginFallback() -> Double" in delivery
    assert "guard acceptsDirectProgress else { return }" in delivery
    assert "acceptsDirectProgress = false" in delivery
    assert "directProgress.observeAndForwardIfActive(" in outbox
    assert "let directFloor = directProgress.beginFallback()" in outbox

    assert "private let attemptsLock = NSLock()" in tests
    assert "private var attemptCount = 0" in tests
    assert "attemptsLock.withLock { attemptCount }" in tests
    assert "func testConcurrentDirectAttemptsAreCountedExactly() async throws" in tests
    assert "waitForConcurrentAttempts: 2" in tests
    assert "XCTAssertEqual(nearby.attempts, 2)" in tests
    assert (
        "func testRetainedDirectProgressAfterFallbackIsIgnored() async throws" in tests
    )
    assert "nearby.emitRetainedProgress()" in tests
    assert "XCTAssertEqual(progress.values, fallbackProgress)" in tests


def test_ios_local_display_name_draft_survives_mid_edit_and_commits_normalized() -> (
    None
):
    app = IOS_APP.read_text()

    nearby_model = app[
        app.index("public final class ScarecrowiOSNearbyViewModel") : app.index(
            "public protocol ScarecrowiOSAccountProviding"
        )
    ]
    assert (
        "@Published public private(set) var localDisplayNameDraft: String"
        in nearby_model
    )
    raw_draft_update = nearby_model[
        nearby_model.index(
            "public func updateLocalDisplayNameDraft"
        ) : nearby_model.index("public func commitLocalDisplayNameDraft")
    ]
    assert "localDisplayNameDraft = value" in raw_draft_update
    commit_draft = nearby_model[
        nearby_model.index(
            "public func commitLocalDisplayNameDraft"
        ) : nearby_model.index("public func setLocalDisplayName")
    ]
    assert "setLocalDisplayName(localDisplayNameDraft)" in commit_draft
    assert "localDisplayNameDraft = localDisplayName" in nearby_model
    assert (
        "commitLocalDisplayNameDraft()"
        in nearby_model[
            nearby_model.index("public func startPairing") : nearby_model.index(
                "public func confirm"
            )
        ]
    )

    nearby_card = app[
        app.index("private var deviceAndTransferCard") : app.index(
            "private struct ScarecrowAccessRow"
        )
    ]
    assert "get: { nearby.localDisplayNameDraft }" in nearby_card
    assert "set: { nearby.updateLocalDisplayNameDraft($0) }" in nearby_card
    assert ".onSubmit { nearby.commitLocalDisplayNameDraft() }" in nearby_card


def test_ios_spoken_annotations_and_bounded_transcript_contract() -> None:
    app = IOS_APP.read_text()
    tests = (
        ROOT / "native" / "ScarecrowiOSTests" / "ScarecrowiOSTests.swift"
    ).read_text()

    editor_start = app.index("private func annotationEditor")
    speaker_editor = app[
        app.index("case .speaker:", editor_start) : app.index(
            "case .context:", editor_start
        )
    ]
    assert 'Section("Speaker hints")' in speaker_editor
    assert "Recording name" not in speaker_editor
    assert "ScarecrowSpokenAnnotationCommand.parse" in app
    assert "for transcript in transcripts where transcript.isFinal" in app
    assert "appliedSpokenCommandTranscriptIDs" in app
    assert "commandToken(words[0])" in app
    assert "isCommandOrPrefix" in app
    assert (
        "let isCompleteCommand = "
        "ScarecrowSpokenAnnotationCommand.parse(transcript.text) != nil" in app
    )
    assert "let isVolatileCommandPrefix = !transcript.isFinal" in app
    assert "return !isCompleteCommand && !isVolatileCommandPrefix" in app
    assert 'lastSpokenCommandConfirmation = "Captured' in app
    transcript_view = app[
        app.index("private var liveTranscriptDisplay") : app.index(
            "private var annotationActionRow"
        )
    ]
    assert "ScrollView" in transcript_view
    assert "ScrollViewReader" in transcript_view
    assert '.id("scarecrow.liveTranscript.bottom")' in transcript_view
    assert ".onChange(of: model.liveTranscriptDisplayText)" in transcript_view
    assert (
        'scrollTo("scarecrow.liveTranscript.bottom", anchor: .bottom)'
        in transcript_view
    )
    assert "maxHeight: 240" not in transcript_view
    assert ".frame(maxWidth: .infinity, maxHeight: .infinity" in transcript_view
    assert ".layoutPriority(1)" in transcript_view
    assert "model.liveTranscripts" not in transcript_view
    capture_root = app[
        app.index("private func rootView") : app.index("private var captureRail")
    ]
    recording_branch = capture_root[
        capture_root.index(
            "if model.captureState == .recording || model.isRecordingPaused"
        ) : capture_root.index("} else {")
    ]
    assert "ScrollView" not in recording_branch
    assert "captureCard" in recording_branch
    assert "maxHeight: .infinity" in recording_branch
    assert '"Scarecrow, context: this is a client call"' in tests
    assert '"Scarecrow speakers: Dave and Sean"' in tests
    assert '"Scarecrow stood in the field"' in tests
    assert (
        '.init(text: "Scarecrow task", startSeconds: 5.5, endSeconds: 5.75, '
        "isFinal: true)" in tests
    )
    assert "testFinalSpokenCommandsApplyOnceAndAreHiddenFromDisplay" in tests


def test_ios_audio_drain_path_is_not_main_actor_isolated() -> None:
    """The drain must stay off the main actor.

    A closure formed inside the ``@MainActor`` engine inherits its isolation.
    Handing such a closure to Dispatch made the first timer tick trap in
    ``dispatch_assert_queue``, which crashed capture on the physical iPhone.
    """
    worker = IOS_AUDIO_WORKER.read_text()
    engine = IOS_SPEECH_ENGINE.read_text()

    assert "final class ScarecrowAudioWorker" in worker
    body = worker[worker.index("final class ScarecrowAudioWorker") :]
    assert "@MainActor" not in body, "The drain type must carry no actor isolation."
    assert "@MainActor\nfinal class ScarecrowAudioWorker" not in worker
    assert "DispatchSource.makeTimerSource" in worker
    assert "dispatchPrecondition(condition: .onQueue(queue))" in worker
    assert "AVAudioConverter" in worker
    assert "closeDurably" in worker

    # The engine may not own any part of the off-main path again.
    assert "DispatchSource.makeTimerSource" not in engine
    assert "AVAudioConverter" not in engine
    assert "scarecrowOnMain" in engine
    assert "DispatchQueue.main.async" not in engine, (
        "Main hops must go through scarecrowOnMain so an off-main caller cannot trap."
    )


def test_ios_input_tap_block_is_built_outside_the_main_actor() -> None:
    """The tap block must not be formed inside the ``@MainActor`` engine.

    Isolation inheritance is lexical, so an inline tap closure carried
    ``@MainActor`` even though it captured no ``self``. AVFAudio then ran it on
    its realtime messenger queue and the executor check trapped on the first
    buffer, killing capture the instant the microphone opened.
    """
    worker = IOS_AUDIO_WORKER.read_text()
    engine = IOS_SPEECH_ENGINE.read_text()

    assert "func scarecrowTapBlock(" in worker
    assert "-> AVAudioNodeTapBlock {" in worker
    body = worker[worker.index("func scarecrowTapBlock") :]
    assert "@MainActor" not in body.split("\n\n")[0], (
        "The tap factory must carry no isolation."
    )

    install = engine[engine.index("input.installTap(") :]
    call = install[: install.index("\n        )")]
    assert (
        "block: scarecrowTapBlock(handoff: handoff, counters: tapCounters)" in call
    ), "The engine must pass the nonisolated factory's block, not an inline closure."
    block_line = next(line for line in call.splitlines() if "block:" in line)
    assert "{" not in block_line, (
        "A trailing closure here re-inherits the engine's isolation."
    )
