"""Structural contracts for the compact native-Mac Capture composition."""

from pathlib import Path

MAC_SOURCE = (
    Path(__file__).resolve().parents[1]
    / "native"
    / "ScarecrowMac"
    / "ScarecrowMac.swift"
)


def capture_section(source: str) -> str:
    """Return the Capture implementation without unrelated screen code."""
    start = source.index("    private var captureScreen: some View {")
    end = source.index("    private var recordingsScreen: some View {")
    return source[start:end]


def annotation_section(source: str) -> str:
    """Return annotation-editor behavior, including the session-name path."""
    start = source.index("private enum ScarecrowMacAnnotationEditor")
    end = source.index("    private func formatElapsed")
    return source[start:end]


def test_capture_uses_overlay_docks_with_transcript_clearance() -> None:
    """Capture controls float over the transcript instead of reserving screen bands."""
    source = MAC_SOURCE.read_text()
    capture = capture_section(source)
    transcript_start = source.index("    private var transcript: some View {")
    transcript_end = source.index("    private func transcriptAlignment")
    transcript = source[transcript_start:transcript_end]

    assert "GeometryReader { geometry in" in capture
    assert "private static let captureWideDockMinimumWidth: CGFloat = 1140" in source
    stacked_dock_choice = (
        "let usesStackedDocks = geometry.size.width < Self.captureWideDockMinimumWidth"
    )
    assert stacked_dock_choice in capture
    assert "HStack(alignment: .top, spacing: 12)" in capture
    assert "VStack(alignment: .leading, spacing: 8)" in capture
    assert capture.count("captureUtilityStrip") == 2
    assert capture.count("audioControlStrip") == 2
    assert "recordingRail\n                        .frame(maxWidth: 560)" in capture
    zero_height_inset = (
        ".safeAreaInset(edge: .bottom, spacing: 0) { Color.clear.frame(height: 0) }"
    )
    assert zero_height_inset in capture
    assert capture.count(".padding(.bottom, Self.captureRecordingDockClearance)") == 1
    cleared_transcript = (
        "transcript\n"
        "                            .frame(maxHeight: .infinity)\n"
        "                            .padding(.top, telemetryDockClearance)"
    )
    assert cleared_transcript in capture
    card_width_clearance = (
        "let telemetryDockClearance = "
        "Self.captureTelemetryDockClearance(for: geometry.size.width)"
    )
    assert card_width_clearance not in transcript
    assert "Self.captureRecordingDockClearance" in transcript
    assert ".padding(.top, telemetryDockClearance)" not in transcript
    transcript_lines = transcript[
        transcript.index("VStack(alignment: .leading, spacing: 10)") : transcript.index(
            '.accessibilityIdentifier("live-transcript")'
        )
    ]
    assert ".padding(.top, telemetryDockClearance)" not in transcript_lines
    assert ".padding(.bottom, Self.captureRecordingDockClearance)" in transcript


def test_name_is_the_fifth_metadata_editor_and_submits_when_active() -> None:
    """Name follows the existing metadata workflow and retains the start payload."""
    source = MAC_SOURCE.read_text()
    annotation = annotation_section(source)
    utility = source[
        source.index("    private var captureUtilityStrip") : source.index(
            "    private var audioControlStrip"
        )
    ]

    assert "case name" in annotation
    assert 'case .name: return "Name"' in annotation
    assert "case .name: return model.sessionName" in annotation
    assert "case .name: return $model.sessionName" in annotation
    assert "case .name: model.submitName()" in annotation
    assert 'TextField("Session name (optional)"' not in utility
    assert "ForEach(ScarecrowMacAnnotationEditor.allCases)" in utility
    name_field = (
        'TextField("Session name (optional)", text: annotationBinding(for: editor))'
    )
    assert name_field in annotation
    assert '.accessibilityIdentifier("session-name")' in annotation
    empty_name_submit = (
        "let canSubmit = editor == .name || isMomentFlagEditor || !isDraftEmpty"
    )
    assert empty_name_submit in annotation
    assert "TextEditor(text: annotationBinding(for: editor))" in annotation
    optional_name_payload = (
        'let payload = sessionName.isEmpty ? [:] : ["session_name": sessionName]'
    )
    assert optional_name_payload in source
    active_recording_guard = (
        "guard runtimeState == .recording || runtimeState == .paused else { return }"
    )
    assert active_recording_guard in source
    assert 'command("name", payload: ["text": value])' in source
