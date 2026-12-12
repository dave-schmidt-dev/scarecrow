"""
iOS recording library, idle-capture guide, outbox, local display-name draft, spoken
annotations, and off-main-actor audio drain/tap wiring.
"""

import plistlib

from tests._native_mvp_contract_support import (
    DESIGN,
    IOS_AUDIO_WORKER,
    IOS_NEARBY_SENDER,
    ROOT,
    configuration_settings,
    ios_app_source,
)
from tests.swift_source import (
    ios_app_tests_source,
    member_body,
    outbox_source,
    speech_engine_source,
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
IOS_NEARBY_DELIVERY = ROOT / "native" / "ScarecrowiOS" / "ScarecrowNearbyDelivery.swift"


def test_ios_recording_library_is_durable_and_independent_from_staging() -> None:
    library = (
        IOS_RECORDING_LIBRARY.read_text() + IOS_RECORDING_LIBRARY_RECORD.read_text()
    )
    outbox = outbox_source()
    app = ios_app_source()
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

    journal = member_body(outbox, "func journalPackage(", "\n    }\n")
    assert journal.index("acquireDeliveryLease") < journal.index(
        "stageJournalPackage"
    ), "the recording lease must precede staging"
    staging = member_body(outbox, "func stageJournalPackage(", "\n    }\n")
    assert staging.index("commitLocalRecording") < staging.index(
        "let packageDir = outboxDirectory"
    ), "library asset must commit before transport staging"
    receipt = member_body(outbox, "func acceptExactReceipt(", "\n    }\n")
    assert receipt.index("saveJournal(proposedRecords: proposed)") < receipt.index(
        "finishAcknowledgement(for: updated)"
    ), "the acknowledged outbox row must commit before finishing delivery"
    finish = member_body(outbox, "func finishAcknowledgement(", "\n    }\n")
    assert finish.index("acknowledgeMacPresence") < finish.index("purgePackageFiles"), (
        "library acknowledgement must commit before staging purge"
    )
    delivery = member_body(outbox, "func deliver(", "\n    }\n")
    assert "finishAcknowledgement(for: record)" in delivery
    retry = member_body(
        IOS_NEARBY_DELIVERY.read_text(), "func retryPersistedUpload(", "\n    }\n"
    )
    assert "outbox.deliver(sessionID: sessionID" in retry, (
        "manual retry must use the same acknowledgement and cleanup path"
    )
    recovery = member_body(outbox, "func loadJournalAndDiscoverPackages(", "\n    }\n")
    assert recovery.index("try saveJournal()") < recovery.index(
        "finishAcknowledgement(for: record)"
    ), "startup must durably reload before retrying acknowledgement cleanup"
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
    app = ios_app_source()
    tests = ios_app_tests_source()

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
    assert "var activeSegmentStartedAt: Date?" in app
    assert "var accumulatedActiveSeconds: TimeInterval = 0" in app
    assert "func activeElapsedSeconds(at date: Date)" in app

    annotation_row = app[
        app.index("private var annotationActionRow") : app.index(
            "func annotationEditor"
        )
    ]
    assert ".labelStyle(.iconOnly)" not in annotation_row
    assert "Image(systemName: action.symbolName)" in annotation_row
    assert "Text(action.title)" in annotation_row
    assert ".frame(height: ScarecrowDesign.Metrics.minimumHitTarget)" in annotation_row

    metadata_editor = app[
        app.index("func recordingMetadataEditor") : app.index("var settingsScreen")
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
    # CLEAR-1: the sheet closes only through a confirmed save, never right after Save.
    assert "Task { await metadataEditor.save(using: model) }" in metadata_editor
    assert ".interactiveDismissDisabled(metadataEditor.isSaving)" in metadata_editor
    assert "metadataEditor.errorMessage" in metadata_editor
    assert "renameTarget = nil" not in app


def test_ios_idle_capture_guide_contract() -> None:
    app = ios_app_source()

    capture_root = app[
        app.index("private func rootView(for destination:") : app.index(
            "private var idleCaptureGuide"
        )
    ]
    assert "if Self.showsIdleCaptureGuide(for: model.captureState)" in capture_root
    assert "idleCaptureGuide" in capture_root
    assert ".frame(maxWidth: .infinity, maxHeight: .infinity)" in capture_root

    idle_guide = app[
        app.index("private var idleCaptureGuide") : app.index(
            "private struct ScarecrowSystemShareSheet"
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
        app.index("private func primaryCaptureAction()") : app.index("var accessCard")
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

    delivery = IOS_NEARBY_DELIVERY.read_text() + outbox_source()
    assert "publishCloudKit" not in delivery
    assert "using iCloud" not in delivery
    assert "ScarecrowCloudTransport" not in delivery
    assert "import OSLog" not in delivery
    assert "Logger(" not in delivery

    # An unreachable Mac is expected and recovered, so its boundary records must
    # not be fault-level. Pin the severity of each boundary call rather than
    # banning error logging from these files outright.
    for boundary in (
        "boundary=connection_ready outcome=failed",
        "boundary=authenticated_hello outcome=failed",
    ):
        call = sender.rindex("ScarecrowLog.shared.", 0, sender.index(boundary))
        assert sender.startswith("ScarecrowLog.shared.warning(", call)


def test_ios_local_display_name_draft_survives_mid_edit_and_commits_normalized() -> (
    None
):
    app = ios_app_source()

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
        app.index("private var deviceAndTransferCard") : app.index("@main")
    ]
    assert "get: { nearby.localDisplayNameDraft }" in nearby_card
    assert "set: { nearby.updateLocalDisplayNameDraft($0) }" in nearby_card
    assert ".onSubmit { nearby.commitLocalDisplayNameDraft() }" in nearby_card


def test_ios_spoken_annotations_and_bounded_transcript_contract() -> None:
    app = ios_app_source()
    tests = ios_app_tests_source()

    editor_start = app.index("func annotationEditor")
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
    # CLEAR-3: appends follow only at the live edge; a reader keeps their position.
    assert (
        "if liveTranscriptFollow.transcriptChanged(isEmpty: text.isEmpty)"
        in transcript_view
    )
    assert ".onScrollPhaseChange" in transcript_view
    assert ".onScrollGeometryChange(for: Bool.self)" in transcript_view
    assert 'Label("Jump to latest", systemImage: "arrow.down")' in transcript_view
    assert "liveTranscriptFollow.jumpToLatest()" in transcript_view
    assert "maxHeight: 240" not in transcript_view
    assert ".frame(maxWidth: .infinity, maxHeight: .infinity" in transcript_view
    assert ".layoutPriority(1)" in transcript_view
    assert "model.liveTranscripts" not in transcript_view
    capture_root = app[
        app.index("private func rootView") : app.index("private var idleCaptureGuide")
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
    engine = speech_engine_source()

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
    engine = speech_engine_source()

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


def test_ios_app_version_and_project_settings_contract() -> None:
    """Pin the explicit iOS plist, selected build inputs, and app version."""
    project_text = (
        ROOT / "native" / "ScarecrowMVP.xcodeproj" / "project.pbxproj"
    ).read_text(encoding="utf-8")
    plist_path = ROOT / "native" / "ScarecrowiOS-Info.plist"
    phone_plist = plistlib.loads(plist_path.read_bytes())
    assert phone_plist["UIBackgroundModes"] == ["audio"]
    assert phone_plist["NSBonjourServices"] == [
        "_scarecrow-pair._tcp",
        "_scarecrow-xfer._tcp",
    ]
    assert phone_plist["NSLocalNetworkUsageDescription"] == (
        "Scarecrow connects directly to the one Mac you explicitly pair "
        "on your local network."
    )
    assert phone_plist["NSMicrophoneUsageDescription"] == (
        "Scarecrow records your meetings on this iPhone and sends them only "
        "to the Mac you pair nearby."
    )
    assert phone_plist["CFBundleIdentifier"] == "$(PRODUCT_BUNDLE_IDENTIFIER)"
    assert phone_plist["CFBundleShortVersionString"] == "$(MARKETING_VERSION)"
    assert phone_plist["CFBundleVersion"] == "$(CURRENT_PROJECT_VERSION)"

    for identifier in ("A00000000000000000000095", "A00000000000000000000096"):
        settings = configuration_settings(project_text, identifier)
        assert "GENERATE_INFOPLIST_FILE = NO;" in settings
        assert "INFOPLIST_FILE = ScarecrowiOS-Info.plist;" in settings
        assert "MARKETING_VERSION = 0.4.1;" in settings
        assert "CURRENT_PROJECT_VERSION = 5;" in settings
        assert "PRODUCT_BUNDLE_IDENTIFIER = com.zerodelta.scarecrow.ios;" in settings
        assert (
            "INFOPLIST_KEY_NSLocalNetworkUsageDescription = "
            f'"{phone_plist["NSLocalNetworkUsageDescription"]}";'
        ) in settings
        assert (
            "INFOPLIST_KEY_NSMicrophoneUsageDescription = "
            f'"{phone_plist["NSMicrophoneUsageDescription"]}";'
        ) in settings
        for service in phone_plist["NSBonjourServices"]:
            assert f'"{service}"' in settings


def test_active_capture_shows_inspectable_transition_history() -> None:
    capture_view = (
        ROOT / "native" / "ScarecrowiOS" / "ScarecrowiOSContentView+Capture.swift"
    ).read_text(encoding="utf-8")
    view_model = (
        ROOT / "native" / "ScarecrowiOS" / "ScarecrowiOSViewModel.swift"
    ).read_text(encoding="utf-8")

    card_start = capture_view.index("var captureCard")
    card_end = capture_view.index("private var audioMeterDisplay", card_start)
    capture_card = capture_view[card_start:card_end]
    assert "captureTransitionHistory" in capture_card
    assert 'Text("CAPTURE CHANGES")' in capture_card
    assert "ForEach(summaries)" in capture_card
    history_id = '.accessibilityIdentifier("scarecrow.captureTransitionHistory")'
    assert history_id in capture_card
    assert '"scarecrow.captureTransition.\\(summary.id)"' in capture_card
    summary = (
        "ScarecrowCaptureTransitionSummary.completed(from: captureTransitionRecords)"
    )
    assert summary in view_model
    assert "mergeDurableCaptureTransitions(from: recordingURL)" in view_model
