"""Archive UI composition contracts supporting causal native state/render tests."""

import re
from pathlib import Path

from tests.helpers import suite_test_files

ROOT = Path(__file__).resolve().parents[1]
MAC = ROOT / "native" / "ScarecrowMac"


def test_confirmed_trash_stops_preview_before_awaiting_file_movement():
    library = (MAC / "Views/ScarecrowRecordingLibraryView.swift").read_text()
    action = library.split('Button("Move to Trash", role: .destructive) {', 1)[1]
    assert action.index("library.stopPlayback(for: row.id)") < action.index(
        "await trash.trash(row, confirmed: true)"
    )
    leaving = library.split(".onDisappear {", 1)[1].split("}", 1)[0]
    assert "library.playback.stop()" in leaving
    assert "library.recoveryPlayer.stop()" in leaving


def test_library_composes_archive_client_without_capture_subscription_mutation():
    screens = (MAC / "Views/ScarecrowMacContentView+Screens.swift").read_text()
    library = (MAC / "Views/ScarecrowRecordingLibraryView.swift").read_text()
    assert "ScarecrowRecordingDocumentClient(bridge: model.bridge" in screens
    assert "ScarecrowRecordingLibraryView(" in screens
    assert "Search title or transcript" in library
    assert "library.search(value)" in library
    assert "searchIncomplete" in library
    assert "row.canonicalDirectoryName" in library
    assert "onEvent =" not in screens + library


def test_recordings_screen_wires_suggest_title_to_the_recordings_model():
    screens = (MAC / "Views/ScarecrowMacContentView+Screens.swift").read_text()
    arguments = screens.split("ScarecrowRecordingLibraryView(", 1)[1].split(
        ".id(shareExporter", 1
    )[0]
    assert re.search(
        r"\bsuggestTitle\s*:\s*\{\s*(?:(?P<row>\w+)\s+in\s+)?"
        r"recordings\.suggestTitle\s*\(\s*for\s*:\s*(?(row)(?P=row)|\$0)\s*,\s*"
        r"bridge\s*:\s*model\.bridge\s*,\s*"
        r"preferences\s*:\s*model\.recordingDefaultsStore\s*\)\s*\}",
        arguments,
    )


def test_detail_mutation_receipts_drafts_and_snapshot_rendering_are_connected():
    model = (MAC / "ViewModels/ScarecrowRecordingDetailViewModel.swift").read_text()
    editing = (
        MAC / "ViewModels/ScarecrowRecordingDetailViewModel+Editing.swift"
    ).read_text()
    view = (MAC / "Views/ScarecrowRecordingDetailView.swift").read_text()
    transcript = (MAC / "Views/ScarecrowRecordingTranscriptSection.swift").read_text()
    inline = (MAC / "Views/ScarecrowRecordingInlineEditor.swift").read_text()
    client = (MAC / "Services/ScarecrowRecordingDocumentClient.swift").read_text()
    document_types = (MAC / "Models/ScarecrowRecordingDocumentTypes.swift").read_text()
    speaker_projection = (
        MAC / "Models/ScarecrowRecordingEffectiveSpeaker.swift"
    ).read_text()
    page_projection = (ROOT / "scarecrow/recording_effective_snapshot.py").read_text()
    transcript_clipboard = (
        MAC / "ViewModels/ScarecrowRecordingDetailViewModel+TranscriptClipboard.swift"
    ).read_text()

    transcript_calls = view.split(
        "private struct ScarecrowRecordingDetailAudioControls", 1
    )[0]
    assert transcript_calls.count("ScarecrowRecordingTranscriptSection(") == 2
    assert (
        len(
            re.findall(
                r"detail:\s*detail,\s*audioPlayback:\s*audioPlayback,\s*"
                r"libraryRoot:\s*audioLibraryRoot,\s*"
                r"selectedAudioChannel:\s*selectedAudioChannel",
                transcript_calls,
            )
        )
        == 2
    )
    assert re.search(
        r"ScarecrowRecordingTranscriptRow\(detail: detail,\s*entry: entry,\s*"
        r"audioPlayback: audioPlayback,\s*libraryRoot: libraryRoot,\s*"
        r"selectedAudioChannel: selectedAudioChannel,\s*"
        r"selectAudioChannel: selectAudioChannel\)",
        transcript,
    )
    assert (
        'ScarecrowRecordingInlineEditor(detail: detail, kind: "transcript", '
        "text: entry.text," in transcript
    )
    assert "entry: entry, effectiveSpeakerParts: effectiveParts)" in transcript
    assert "effectiveSpeakerResolved ? effectiveSpeaker : speaker" in document_types
    assert 'dict["effective_speaker_parts"]' in speaker_projection
    assert "let effectiveParts = entry.effectiveSpeakerParts" in transcript
    assert "let speaker = entry.displaySpeaker" in transcript
    assert "entry.effectiveSpeakerParts" in transcript_clipboard
    assert "entry_enrichment=enrich_entry" in page_projection
    sections_call = (
        "ScarecrowRecordingSummarySectionsView(detail: detail, summary: summary)"
    )
    assert sections_call in view
    sections = (MAC / "Views/ScarecrowRecordingSummarySectionsView.swift").read_text()
    assert 'kind: "summary"' in sections
    assert "section: section.index" in sections
    assert "ScarecrowRecordingTaskRowsEditor(detail: detail)" in transcript
    rows = (MAC / "Views/ScarecrowRecordingTaskRowsEditor.swift").read_text()
    assert "detail.editTaskRows" in rows
    assert ".onExitCommand { Task { await detail.escapeInline() } }" in rows
    assert "await detail.flushInline(seal: true)" in rows
    assert 'kind: "transcript"' in transcript
    assert inline.index("highlightedEntry == entry.id") < inline.index(
        "!effectiveSpeakerParts.isEmpty"
    )
    assert ".onTapGesture { begin() }" in inline
    assert "detail.beginInline(kind: kind, text: text, entry: entry)" in inline
    # Keyboard reach: focusable, and Space or Return starts the edit.
    assert ".focusable()" in inline
    assert ".onKeyPress(keys: [.space, .return])" in inline
    assert "detail.setInlineText" in inline
    assert "Task.sleep(for: .milliseconds(450))" in editing
    assert "await self.flushInline()" in editing
    assert "await detail.flushInline(seal: true)" in inline
    assert ".onExitCommand { Task { await detail.escapeInline() } }" in inline
    assert "!draft.hasSent && draft.pending == nil && !draft.inFlight" in editing
    assert "await detail.undo()" in inline
    export_sheet = (MAC / "Views/ScarecrowRecordingExportSheet.swift").read_text()
    export_model = (
        MAC / "ViewModels/ScarecrowRecordingExportViewModel.swift"
    ).read_text()
    clipboard_writer = (MAC / "Services/ScarecrowClipboardTextWriter.swift").read_text()
    assert "ScarecrowRecordingExportSheet(model: model" in view
    assert "detail.exportText(to: url)" not in view
    assert "model.prepare(row: row, document: document)" in export_sheet
    assert "model.chooseAndSave" in export_sheet
    assert 'Button("Copy Transcript"' in view
    assert "detail.copyTranscript(recordingID: row.canonicalDirectoryName)" in view
    assert "scarecrow.recording.copyTranscript.status" in view
    assert 'Button("Copy Summary"' in view
    assert "detail.copySummary(recordingID: row.canonicalDirectoryName)" in view
    summary_clipboard = (
        MAC / "ViewModels/ScarecrowRecordingDetailViewModel+SummaryClipboard.swift"
    ).read_text()
    assert "ScarecrowClipboardTextWriter.write(text, to: .general)" in summary_clipboard
    assert "ScarecrowTranscriptTimelineItem.merge(" in transcript_clipboard
    assert "document.speakerSplitParts(for: entry)" in transcript_clipboard
    assert (
        "ScarecrowClipboardTextWriter.write(text, to: .general)" in transcript_clipboard
    )
    assert "ScarecrowClipboardTextWriter.write(text, to: .general)" in export_model
    assert "pasteboard.clearContents()" in clipboard_writer
    assert "pasteboard.setString(text, forType: .string)" in clipboard_writer
    assert clipboard_writer.index("guard !text.trimming") < clipboard_writer.index(
        "pasteboard.clearContents()"
    )
    assert "model.copy(recordingID: row.canonicalDirectoryName)" in export_sheet
    assert "ShareLink(item: text)" in export_sheet
    assert "Open Share Sheet" not in export_sheet
    assert ".task(id: model.options)" in export_sheet
    assert 'Button("Retry Export")' in export_sheet
    assert "model.isCancelling" in export_sheet
    assert "String(data: bytes, encoding: .utf8)" in export_model
    assert (
        "expectedRecordingID == nil || "
        "artifact.selection.recordingID == expectedRecordingID" in export_model
    )
    assert 'name: "recording_export"' in export_model
    assert "ScarecrowRecordingExportArtifact.decode" in export_model
    assert "artifact.verifiedBytes()" not in model
    assert "document.correctedText.write" not in model

    assert '"human_draft": draft' in client
    assert '"expected_revision": expectedRevision' in client
    assert '"expected_source_sha256": expectedSourceSHA256' in client
    assert "descriptor.payloadDigest ==" in editing
    assert "descriptor.requestDigest ==" in editing
    assert "loaded.receipts.contains" in editing
    assert "receipt.requestDigest == digest" in editing
    assert "selection == generation" in editing
    assert "current.pending?.nonce == request.nonce" in editing
    assert "draft.mutationID == nil" in model
    assert "draft.intentID" in editing
    assert '"acknowledge_nonundoable": acknowledge' in editing
    assert "guard !acknowledge || draft.explanation != nil" in editing
    assert "detail.retryInline(acknowledge: true)" in inline
    assert "detail.retryInline()" in inline
    assert "detail.cancelInlineTransaction()" in inline
    assert 'Button("Save changes")' not in view + inline

    assert "ScarecrowSummaryMarkdownView(markdown: summary)" in view
    assert "Notes & Tasks" in transcript
    assert "reports remain original-source snapshots" in transcript
    assert "Selected summary freshness follows its verified input digest" in transcript
    assert "Original-source snapshot" in view
    assert "retainedCorrections" in view


def test_offscreen_native_fixtures_and_python_contract_are_registered():
    render = (
        ROOT / "native/ScarecrowMacTests/ScarecrowRecordingRenderTests.swift"
    ).read_text()
    assert "SCARECROW_RECORDINGS_RENDER_DIR" in render
    assert "NSHostingView" in render
    assert "bitmapImageRepForCachingDisplay" in render
    assert "[900, 380]" in render
    assert "colors.count" in render
    assert "tests/test_recording_library_ui_contract.py" in suite_test_files()


def test_legacy_recovery_notice_routes_to_filter_and_requires_new_run_confirmation():
    screens = (MAC / "Views/ScarecrowMacContentView+Screens.swift").read_text()
    capture = (MAC / "Views/ScarecrowMacContentView+Capture.swift").read_text()
    detail = (MAC / "Views/ScarecrowRecordingDetailView.swift").read_text()
    library = (MAC / "Views/ScarecrowRecordingLibraryView.swift").read_text()
    root = (MAC / "Views/ScarecrowMacContentView.swift").read_text()
    layout = (MAC / "Views/ScarecrowMacContentView+Layout.swift").read_text()
    recordings = (MAC / "ViewModels/ScarecrowMacRecordingsViewModel.swift").read_text()
    row_types = (MAC / "Models/ScarecrowMacRecordingTypes.swift").read_text()
    controls = (
        MAC / "ViewModels/ScarecrowLocalRecorderViewModel+Controls.swift"
    ).read_text()

    assert 'Button("Review recordings")' in capture
    assert "recordings.filter = .recovery" in capture
    assert "selection = .recordings" in capture
    assert "case .legacyReprocess(let markerDigest)" in screens
    assert '"action": "reprocess_legacy"' in controls
    assert "model.recoverProcessing(sessionID: row.canonicalDirectoryName)" in screens
    assert "audioImport.reconfigure(recordingsRoot: directory, quota: quota)" in layout
    assert "recordings.reconfigure(recordingsDirectory: directory)" in layout
    assert 'case recovery = "Needs recovery"' in recordings
    assert "case .recovery: matchesFilter = row.needsRecovery" in recordings
    assert (
        "case .legacyReprocess, .legacyUnavailable, "
        ".noRecoverableAudio, .audioImportResume, .phoneImportResume: true" in row_types
    )
    assert 'Button("Reprocess as a new run")' in detail
    assert "does not resume that old decision" in detail
    assert 'Button("Review recovery options")' in library
    assert "model.pipelineFinishedRevision" in root
    assert "recordings.isRefreshing" in root


def test_row_trash_control_reuses_the_one_confirmation_and_names_the_filter_count():
    library = (MAC / "Views/ScarecrowRecordingLibraryView.swift").read_text()
    controls = (
        MAC / "ViewModels/ScarecrowMacRecordingsViewModel+LibraryControls.swift"
    ).read_text()
    native_tests = (
        ROOT / "native/ScarecrowMacTests/ScarecrowMacLibraryStateTests.swift"
    ).read_text()

    # Move to Trash sits beside the row and opens the single shared dialog.
    assert "trashButton(row)" in library
    assert "Button { confirmsTrash = row }" in library
    assert library.count('.confirmationDialog("Move recording to Trash?"') == 1
    assert "await trash.trash(row, confirmed: true)" in library
    assert '"scarecrow.recordings.trash.\\(row.canonicalDirectoryName)"' in library
    # A disabled control always explains itself; the backend still refuses INV-5.
    assert "ScarecrowMacRecordingsViewModel.trashUnavailableReason(row)" in library
    assert ".help(reason ??" in library
    assert "trash.pendingAddress == nil && !exportPending" in library
    assert "row.processingState == .complete" in controls
    # The count names the active filter ("Interrupted: 7").
    assert "Text(library.matchingCountLabel)" in library
    assert '"\\(filter.rawValue): \\(count)"' in controls
    assert "testTrashDrainStopsTheRowPlayingWithoutWaitingOnItsOwnLease" in native_tests
    render = (
        ROOT / "native/ScarecrowMacTests/ScarecrowRecordingRenderTests.swift"
    ).read_text()
    assert "library-interrupted-\\(width).png" in render
