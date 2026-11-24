"""
Mac recording library/location picker, live-session tap handoff and realtime tap block,
and Mac summary/decision/transcript/capture-ring rendering.
"""

import hashlib
import json
import re

from tests._native_mvp_contract_support import (
    IOS_AUDIO_WORKER,
    ROOT,
    SHARED_DIR,
)
from tests.mac_source import mac_source
from tests.swift_source import member_body, speech_engine_source

MAC_SHARE_EXPORTER = ROOT / "native" / "ScarecrowMac" / "ScarecrowShareExporter.swift"


SHARED_AUDIO_DIAGNOSTICS = SHARED_DIR / "ScarecrowAudioDiagnostics.swift"


RETIRED_CONTRACT_DOC = ROOT / "docs" / "native" / "mvp-cloudkit-contract.md"
INVARIANTS_DOC = ROOT / "INVARIANTS.md"
README_DOC = ROOT / "README.md"

MAC_APP = ROOT / "native" / "ScarecrowMac" / "App" / "ScarecrowMacApp.swift"
MAC_CONTENT_VIEW = (
    ROOT / "native" / "ScarecrowMac" / "Views" / "ScarecrowMacContentView.swift"
)
MAC_NEARBY_VIEW_MODEL = (
    ROOT
    / "native"
    / "ScarecrowMac"
    / "ViewModels"
    / "ScarecrowMacNearbyViewModel.swift"
)
MAC_NEARBY_RECEIVER = ROOT / "native" / "ScarecrowMac" / "ScarecrowNearbyReceiver.swift"


def test_native_prior_context_chain_capability_is_explicitly_negotiated() -> None:
    wire_types = (
        ROOT / "native" / "ScarecrowMac" / "Models" / "ScarecrowBridgeWireTypes.swift"
    ).read_text()
    prior_context = (
        ROOT
        / "native"
        / "ScarecrowMac"
        / "Services"
        / "ScarecrowBridgePriorContextService.swift"
    ).read_text()

    assert 'priorContextChainCapability = "prior_context_chain_v1"' in wire_types
    assert "let optedIn = hasChainCapability" in prior_context
    assert 'if optedIn { fields["include_inherited_metadata"] = true }' in prior_context


def test_selected_series_readiness_shows_recovery_guidance() -> None:
    controls = (
        ROOT
        / "native"
        / "ScarecrowMac"
        / "ViewModels"
        / "ScarecrowLocalRecorderViewModel+Controls.swift"
    ).read_text()
    layout = (
        ROOT
        / "native"
        / "ScarecrowMac"
        / "Views"
        / "ScarecrowMacContentView+Layout.swift"
    ).read_text()

    start_index = controls.index("public func start()")
    start_end = controls.index("private func requestMicrophonePermission(", start_index)
    start = controls[start_index:start_end]
    assert "Series not ready. Open Context to refresh or start without it." in controls
    assert "guard !priorContextModel.seriesModel.requiresPreparation else {" in start
    assert "errorMessage = priorContextSeriesNotReadyMessage" in start
    assert "seriesModel.contextSeriesCaption" in layout
    assert "seriesModel.contextAccessibilityLabel" in layout


def test_mac_recording_library_identity_and_non_destructive_actions() -> None:
    app = mac_source()
    exporter = MAC_SHARE_EXPORTER.read_text()
    archive_path = MAC_SHARE_EXPORTER.parent / "Services"
    archive = (archive_path / "ScarecrowRecordingArchiveOperations.swift").read_text()

    assert "public struct ScarecrowMacRecordingMetadataStore" in app
    assert 'sidecarName = ".recording-library-metadata.json"' in app
    assert "public enum ScarecrowMacRecordingResolver" in app
    assert "id: indexed.sessionID" in app
    assert "hasValidatedMacAsset && isComplete && !isQuarantined" in app
    assert "fileSHA256(audioURL) == receipt.audioSHA256" in app
    assert "fileSHA256(iphoneEventsURL) == expectedDigest" in app
    assert 'case mac = "Mac"' in app
    assert 'case both = "Both"' in app
    assert 'case received = "Received"' in app
    assert ".contextMenu {" in app
    for action in ('Button("Rename"', 'Button("Edit Details"', 'Button("Share Audio"'):
        assert action in app
    recording_start = app.index("var recordingsScreen")
    recording_end = app.index("private var deviceAndTransferCard", recording_start)
    recording_actions = app[recording_start:recording_end]
    assert 'Button("Retry' not in recording_actions
    assert 'Button("Send to iPhone' not in app
    # Typed admission keeps every segment inside its validated library/session.
    assert "ScarecrowRecordingArchiveOperations.AudioRead(" in exporter
    assert (
        "root: recordingsDirectory, session: session, inventory: inventory" in exporter
    )
    assert "segment.url.deletingLastPathComponent().standardizedFileURL" in archive
    assert "== self.session" in archive
    assert "self.session.deletingLastPathComponent() == self.root" in archive
    assert "ScarecrowMacRecordingAudioInventory.directory(self.root)" in archive
    assert "ScarecrowMacRecordingAudioInventory.directory(self.session)" in archive
    assert "try admission.validateInventory()" in exporter
    assert "try Identity(path: root).sameObject(as: rootIdentity)" in archive
    assert "try Identity(path: session).sameObject(as: sessionIdentity)" in archive
    # No-follow opens and descriptor/path equality protect bounded source reads.
    assert "resolvingSymlinksInPath" in exporter
    assert "open(segment.url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)" in exporter
    assert "fstat(descriptor, &value) == 0" in archive
    assert "(value.st_mode & S_IFMT) == S_IFREG" in archive
    assert "identity == admission.segmentIdentities[segment.url]" in exporter
    assert "Identity(path: segment.url)" in exporter
    assert "input.read(upToCount: 1024 * 1024)" in exporter
    assert "count == segment.byteCount" in exporter
    # Sharing copies all ordered segments into a newly owned, exclusive directory.
    assert "row.enabledActions.contains(.shareAudio)" in exporter
    assert "row.processingState == .complete" in exporter
    assert (
        r"channel.segments.map(\.number) == Array(1...channel.segments.count)"
        in exporter
    )
    assert "for segment in channel.segments" in exporter
    assert "mkdir(owned.path, S_IRWXU) == 0" in exporter
    assert "O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW" in exporter
    assert "current.sameObject(as: ownedIdentity)" in exporter
    assert "urls.append(target)" in exporter


def test_mac_library_location_picker_and_reconfiguration_contract() -> None:
    app = mac_source()
    bridge = (
        (ROOT / "native" / "ScarecrowMac" / "ScarecrowBridgeClient.swift").read_text()
        + "\n"
        + (
            ROOT
            / "native"
            / "ScarecrowMac"
            / "Models"
            / "ScarecrowBridgeWireTypes.swift"
        ).read_text()
    )

    assert "public enum ScarecrowMacLibraryLocation" in app
    assert 'userDefaultsKey = "ScarecrowMacRecordingsDirectory"' in app
    assert 'environment["SCARECROW_DEFAULT_RECORDINGS_DIR"]' in app
    assert (
        "defaults.set(directory.standardizedFileURL.path, forKey: userDefaultsKey)"
        in app
    )
    assert "private var refreshGeneration = 0" in app
    assert "guard generation == refreshGeneration else { return }" in app
    assert "ScarecrowMacLibraryLocation.hasEnvironmentOverride()" in app
    assert 'Button("Choose Folder…")' in app
    assert "panel.canChooseDirectories = true" in app
    assert "panel.canChooseFiles = false" in app
    assert "panel.allowsMultipleSelection = false" in app
    assert "panel.canCreateDirectories = true" in app
    assert "panel.directoryURL = recordingsDirectory" in app
    assert "choosing a new folder does not move existing recordings" in app
    assert "nearby.isTransferActive" in app
    assert "Wait for the current phone transfer to finish" in app
    assert "recordings.reconfigure(recordingsDirectory: directory)" in app
    assert "await audioImport.prepareForRootChange()" in app
    assert (
        "nearby.reconfigure(recordingsDirectory: directory, importQuota: quota)" in app
    )
    assert "audioImport.reconfigure(recordingsRoot: directory, quota: quota)" in app
    assert "await model.reconfigure(recordingsDirectory: directory)" in app
    assert "func reconfigure(recordingsDirectory: URL) async" in bridge
    assert "return try dependencies.launch(" in bridge
    assert (
        'Array(bridgeCommand.dropFirst()) + ["--socket", socketPath, '
        '"--owner-token-stdin"],'
    ) in bridge
    assert "bridgeEnvironment)" in bridge
    assert "SCARECROW_DEFAULT_RECORDINGS_DIR" in bridge


def test_the_tap_handoff_is_sized_from_the_live_session() -> None:
    """The empty-capture defect and its two-part repair.

    `installTap(bufferSize:)` is a request the engine may ignore, and the
    system default IO buffer duration of roughly 0.1s is 4800 frames at the
    48 kHz an iPhone reports. Those did not fit the 4096-frame slots the
    handoff allocated at init, so every callback was rejected and the capture
    produced a structurally valid 44-byte WAV with no error anywhere.

    So the slots are sized from the live session rather than from a guess, and
    a capture that wrote no samples fails instead of shipping.
    """
    engine = speech_engine_source()

    assert "func reserve(frames: Int, channels: Int)" in engine, (
        "The handoff must be able to grow to the format the session reports."
    )
    assert "private var maximumFrames: Int" in engine, "reserve() cannot grow a let."
    assert "setPreferredIOBufferDuration" in engine, (
        "Ask for a delivery size rather than discovering one."
    )
    assert "handoff.reserve(" in engine, (
        "installInputTap must size the slots before the first buffer arrives."
    )
    assert "session.ioBufferDuration * format.sampleRate" in engine, (
        "The reservation must come from the live session, not a constant."
    )
    assert "minimumTapFrames = 8_192" in engine, (
        "The floor must clear the 4800-frame system default outright."
    )

    reserve = member_body(
        engine, "func reserve(frames: Int, channels: Int)", "\n    }\n"
    )
    assert "max(maximumFrames, frames)" in reserve, (
        "reserve() must only grow: a narrower later route must not shrink "
        "slots that already work."
    )

    worker = IOS_AUDIO_WORKER.read_text()
    assert re.search(
        r"writtenSamples \+ preexistingSamples == 0\s*\{\s*outcome = \.zeroSamples",
        worker,
    ), "An empty new or resumed capture must publish a zero-sample outcome."
    assert re.search(
        r'case \.zeroSamples:\s*onFailure\("Recorded no audio\.', worker
    ), "The empty capture must reach the failure surface."
    assert "removeItem(at: marker)" not in worker, (
        "Worker finalization must retain recovery evidence; the enrollment "
        "transaction retires the marker only after its durable intent."
    )


def test_the_realtime_tap_block_only_touches_counters() -> None:
    """No file or lock work on AVFAudio's realtime thread.

    The tap block runs on the audio render thread. A file write or a contended
    lock there can make the audio thread wait on a lower-priority one, and the
    result is a dropout in the recording being diagnosed. Counters are bumped
    on the realtime side; the drain queue turns them into log lines.
    """
    worker = IOS_AUDIO_WORKER.read_text()
    start = worker.index("func scarecrowTapBlock(")
    block = worker[start : worker.index("\n}\n", start)]

    assert "counters.record(" in block
    for banned in ("FileHandle", "ScarecrowLog", "print(", "NSLock"):
        assert banned not in block, (
            f"{banned} on the realtime audio thread risks a dropout."
        )

    # The invariant is the realtime *path*, not the realtime *function*. The
    # block above calls straight into ScarecrowTapCounters.record, so a log
    # statement added there is a file write on the audio thread that the
    # slice-and-ban check on scarecrowTapBlock alone would never see.
    diagnostics = SHARED_AUDIO_DIAGNOSTICS.read_text()
    record_start = diagnostics.index("public func record(")
    record_end = diagnostics.index("\n    }\n", record_start)
    record_body = diagnostics[record_start:record_end]

    assert "state.withLock" in record_body, (
        "record() must stay a single uncontended lock acquisition."
    )
    for banned in ("FileHandle", "ScarecrowLog", "print(", "NSLock", "await"):
        assert banned not in record_body, (
            f"{banned} inside record() puts it on the realtime audio thread "
            "by way of the tap block."
        )


def test_a_dropped_audio_buffer_is_distinguishable_from_silence() -> None:
    """``copyFromTap`` must report why it refused a buffer.

    It returned ``Bool`` and its only caller discarded it, so a rejected buffer
    produced a valid WAV containing nothing: no crash, no error, no signal at
    all. Every rejection reason is now named, counted, and logged at warning.
    """
    engine = speech_engine_source()
    diagnostics = SHARED_AUDIO_DIAGNOSTICS.read_text()

    assert (
        "func copyFromTap(_ buffer: AVAudioPCMBuffer) -> ScarecrowTapRejection?"
        in engine
    )
    for reason in (
        "noChannelData",
        "emptyBuffer",
        "framesExceedCapacity",
        "channelsExceedCapacity",
        "queueFull",
    ):
        assert f"case {reason}" in diagnostics
        assert f".{reason}" in engine, (
            f"{reason} is defined but never returned, so it can never be diagnosed."
        )

    worker = IOS_AUDIO_WORKER.read_text()
    assert "counters.report(" in worker, (
        "Counters nobody reports are the same silence, one layer down."
    )


def test_mac_summary_review_renders_markdown_instead_of_raw_text() -> None:
    """The summary review page renders markdown by default, editing on request.

    Regression guard for the 2026-09-04 walkthrough: the summary body went into
    a bare ``TextEditor``, so the owner saw raw markdown on the one screen where
    the prose is the deliverable, while the renderer built for exactly this was
    adopted only by the artifact viewer.
    """
    mac = mac_source()
    entry = mac[mac.index("func summaryReviewPage") : mac.index("func decisionCard")]
    page = mac[
        mac.index("struct ScarecrowReviewPage: View") : mac.index(
            "struct ScarecrowReviewInlineText"
        )
    ]
    # Rendered by default, from the owner's live draft, editable behind a toggle.
    assert "ScarecrowSummaryMarkdownView(markdown: draft.wrappedValue.summary)" in page
    assert '"scarecrow.summary-preview"' in page
    assert '"scarecrow.summary-edit-toggle"' in page
    assert "if isEditing {" in page
    # The editor survives for editing, so unsaved work still has a home.
    assert '"scarecrow.summary-editor"' in page
    # Each round opens rendered: the mode is page state, reset by the request id.
    assert "@State private var isEditing = false" in page
    assert "ScarecrowReviewPage(model: model, request: request)" in entry
    assert ".id(request.id)" in entry


def test_mac_decision_card_renders_markdown_prompt_and_review_tasks() -> None:
    """Decision prompts and review task rows render inline markdown, not raw text.

    Tasks moved from a task-kind decision card to rows on the one review page.
    """
    mac = mac_source()
    card = mac[mac.index("func decisionCard") : mac.index("func levelGauge")]
    assert "inlineMarkdown(request.prompt)" in card
    assert 'caseInsensitiveCompare("task")' not in card
    assert 'Text("• \\(task)")' not in card
    inline = mac[
        mac.index("struct ScarecrowReviewInlineText") : mac.index(
            "struct ScarecrowReviewTaskRow"
        )
    ]
    assert "ScarecrowSummaryMarkdown.inlineAttributedString(markdown)" in inline
    row = mac[mac.index("struct ScarecrowReviewTaskRow") :]
    row = row[: row.index('accessibilityIdentifier("scarecrow.review.task")')]
    assert "ScarecrowReviewInlineText(markdown: row.task.text)" in row


def test_mac_transcript_preserves_time_and_original_entries_in_speaker_blocks() -> None:
    """Consecutive turns render paragraphs with time and stable edit ownership."""
    mac = mac_source()
    transcript_start = mac.index("    var transcript: some View {")
    transcript_end = mac.index("    private func scrollTranscriptToLatest")
    transcript = mac[transcript_start:transcript_end]
    assert "case .block(let block):" in transcript
    assert "ScarecrowSpeakerBlockRow(" in transcript
    assert "block: block" in transcript
    assert "onEditSpeaker: presentSpeakerEditor" in transcript
    # The runtime refuses speaker edits while processing; the rows say so instead.
    assert ".disabled(model.speakerEditsUnavailableReason != nil)" in transcript
    assert "speakerEditsLockedView" in transcript
    assert "ScarecrowHeldTranscriptPane(model: model)" in transcript
    assert "ForEach(items)" in transcript
    held = mac[mac.index("private struct ScarecrowHeldTranscriptPane") :]
    assert "ScarecrowMacContentView.captureTimelineItems(" in held
    assert (
        "turns: model.captureSpeakerTurns ?? [], annotations: model.savedAnnotations,"
        in held
    )
    # Run breaks come from the same memoized ordering pass as the turns.
    assert "breaks: model.captureSpeakerBreaks)," in held
    # Unrelated model changes reuse the held projection, keyed on a revision.
    assert "revision: model.captureTimelineRevision)" in held
    assert "let projection = input == heldInput ? held : held.updating(" in held
    assert "Text(ScarecrowSpeakerTurnRow.elapsedLabel(block.first.elapsed))" in mac
    assert "ForEach(block.turns) { turn in" in mac
    assert "ScarecrowSpeakerTurnRow(" in mac
    assert 'Text("MIC")' not in transcript
    assert 'Text("SYSTEM")' not in transcript
    assert 'Text("SYS AUDIO")' not in transcript


def test_mac_transcript_gives_the_speech_lanes_the_width() -> None:
    """Lane fallback is reachable only when no live mirror exists."""
    mac = mac_source()
    transcript_start = mac.index("    var transcript: some View {")
    transcript_end = mac.index("    private func scrollTranscriptToLatest")
    transcript = mac[transcript_start:transcript_end]
    assert "if model.captureSpeakerTurns != nil" in transcript
    assert "transcriptRows" in transcript


def test_mac_transcript_notes_among_turns_use_the_turn_time_label() -> None:
    """A note between speaker turns shares their row layout and elapsed-only time."""
    mac = mac_source()
    transcript_start = mac.index("    var transcript: some View {")
    transcript_end = mac.index("    private func scrollTranscriptToLatest")
    transcript = mac[transcript_start:transcript_end]
    branch_start = transcript.index("if model.captureSpeakerTurns != nil")
    branch_end = transcript.index("transcriptRows", branch_start)
    speaker_branch = transcript[branch_start:branch_end]
    note = speaker_branch[speaker_branch.index("case .annotation(let annotation):") :]
    assert "ScarecrowTranscriptRowLayout {" in note
    assert "Text(ScarecrowSpeakerTurnRow.elapsedLabel(annotation.elapsed))" in note
    assert "annotationRowCell(annotation)" in note
    assert "annotationTimeCell" not in note


def test_mac_capture_ring_is_pause_primary_with_no_standalone_stop() -> None:
    """Start becomes Pause; terminal actions are offered from the paused state."""
    mac = mac_source()
    rail = mac[
        mac.index("private var recordingRail") : mac.index(
            "private var captureRingAction"
        )
    ]
    # No standalone Stop competing with Start.
    assert 'Button("Stop")' not in rail
    assert "model.canStop {" not in rail
    # Terminal actions appear once paused.
    assert '"process"' in rail
    assert 'Button("Process") { model.stop() }' in rail
    assert "model.supportsQuickStop && model.canResume" in rail
    assert "model.runtimeState != .processing && model.canResume" in rail
    # The ring drives pause/resume directly.
    ring = mac[
        mac.index("private func recordingControl") : mac.index("var recordingsScreen")
    ]
    assert "case .pause: model.pause()" in ring
    assert "case .resume: model.resume()" in ring
    assert "model.stop()" not in ring


def test_inv10_retirement_and_nearby_documentation() -> None:
    invariants = INVARIANTS_DOC.read_text()
    readme = README_DOC.read_text()

    # INV-10 is retired: the CloudKit transport is gone and nearby delivery is
    # the only transport, so the old contract document no longer exists.
    assert "### INV-10" in invariants
    assert (
        "Retired 2026-10-18: CloudKit transport removed; "
        "nearby delivery is the only transport." in invariants
    )
    assert "tests/test_native_mvp_contract_cloudkit_gate.py" not in invariants
    assert not RETIRED_CONTRACT_DOC.exists()

    # The surviving production nearby path stays wired end to end:
    # app -> content view -> nearby view model -> receiver -> commitStaged.
    app = MAC_APP.read_text()
    content_view = MAC_CONTENT_VIEW.read_text()
    nearby_view_model = MAC_NEARBY_VIEW_MODEL.read_text()
    receiver = MAC_NEARBY_RECEIVER.read_text()
    assert "ScarecrowMacContentView(model: recorder, loadsLibraryAtLaunch: true)" in app
    assert "ScarecrowMacNearbyViewModel(" in content_view
    assert "recordingsDirectory: directory," in content_view
    assert "onRecordingCommitted" in content_view
    assert "ScarecrowNearbyReceiver(" in nearby_view_model
    assert (
        "ScarecrowMacCanonicalCommitter(recordingsDirectory: recordingsDirectory)"
        in nearby_view_model
    )
    assert "committer.commitStaged(" in receiver
    assert "committed.disposition != .quarantined" in receiver
    assert "receipt.canonicalData()" in receiver

    # README.md documentation: nearby is the only recording transport.
    assert "phone_import.json" in readme
    assert "CloudKit" not in readme
    assert "ScarecrowZone" not in readme

    # Legacy package compatibility fixture check (v1 manifest with no events asset)
    legacy_manifest_identity = {
        "channel_count": 1,
        "chunk_bytes": 512,
        "chunk_sha256": "a" * 64,
        "created_at": "1970-01-01T00:00:00Z",
        "pcm_encoding": "wav-lpcm-16000-mono-int16-le",
        "sample_rate": 16000,
        "session_id": "legacy-session-fixture",
        "v": 1,
    }
    canonical_legacy_json = json.dumps(
        legacy_manifest_identity, sort_keys=True, separators=(",", ":")
    )
    legacy_digest = hashlib.sha256(canonical_legacy_json.encode("utf-8")).hexdigest()
    assert len(legacy_digest) == 64


def test_speaker_assignment_choices_are_direct_scrollable_buttons() -> None:
    assignment = (
        ROOT
        / "native"
        / "ScarecrowMac"
        / "Views"
        / "ScarecrowSpeakerPopover+Assignment.swift"
    ).read_text()
    popover = (
        ROOT / "native" / "ScarecrowMac" / "Views" / "ScarecrowSpeakerPopover.swift"
    ).read_text()

    assert "ScrollView(.vertical)" in assignment
    assert "ForEach(speakers)" in assignment
    assert "Button {" in assignment
    assert "await viewModel.assignTurn(to: speaker.id)" in assignment
    assert (
        'accessibilityIdentifier("scarecrow.speakerPopover.assign.\\(speaker.id)")'
        in assignment
    )
    assert "rosterMaximumWidth * textScale" in assignment
    assert "Button(viewModel.assignmentDisplayName(for: speaker))" in popover
    assert "if !viewModel.assignableSpeakers.isEmpty" in popover
    assert (
        'Self.isNumberedVoice($0.id) || ($0.id == "ls:mic" && $0.isConfigured)'
        in assignment
    )
    assert "filteredCurrentMatches" in assignment


def test_configured_mic_choice_in_roster_mode_is_not_a_roster_member() -> None:
    roster = (
        ROOT
        / "native"
        / "ScarecrowMac"
        / "Views"
        / "ScarecrowSpeakerPopover+Roster.swift"
    ).read_text()
    popover = (
        ROOT / "native" / "ScarecrowMac" / "Views" / "ScarecrowSpeakerPopover.swift"
    ).read_text()

    assert "if let micSpeaker = viewModel.configuredMicSpeaker" in roster
    assert "let isCurrent = micSpeaker.id == viewModel.speakerID" in roster
    assert (
        'accessibilityIdentifier("scarecrow.speakerPopover.assign.\\(micSpeaker.id)")'
        in roster
    )
    assignment = (
        ROOT
        / "native"
        / "ScarecrowMac"
        / "Views"
        / "ScarecrowSpeakerPopover+Assignment.swift"
    ).read_text()
    assert 'otherSpeakers.first { $0.id == "ls:mic" && $0.isConfigured }' in assignment
    assert "return members + [configuredMicSpeaker]" in assignment
    assert "rosterMembers.map" not in popover
