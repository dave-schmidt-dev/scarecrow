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


def test_capture_uses_one_full_width_top_bar_without_dock_clearance() -> None:
    """Capture controls occupy one top bar directly above the transcript."""
    source = MAC_SOURCE.read_text()
    capture = capture_section(source)
    transcript_start = source.index("    private var transcript: some View {")
    transcript_end = source.index("    private func transcriptAlignment")
    transcript = source[transcript_start:transcript_end]

    assert "GeometryReader" not in capture
    top_bar_start = capture.index("HStack(alignment: .center, spacing: 12)")
    top_bar_end = capture.index(
        "                if case .degraded = model.connectionState", top_bar_start
    )
    top_bar = capture[top_bar_start:top_bar_end]
    assert ".frame(maxWidth: .infinity" in top_bar
    assert "captureUtilityStrip" in top_bar
    assert "audioControlStrip" in top_bar
    assert "recordingRail" in top_bar
    assert top_bar.count("recordingRail") == 1
    assert (
        ".safeAreaInset(edge: .bottom, spacing: 0) { Color.clear.frame(height: 0) }"
        in capture
    )
    compact_recording_group = (
        "recordingRail\n                        .fixedSize(horizontal: true"
    )
    assert compact_recording_group in top_bar
    assert top_bar.count("Divider().frame(height: 52)") == 2
    assert "captureWideDockMinimumWidth" not in source
    assert "captureRecordingDockClearance" not in source
    assert "captureTelemetryDockClearance" not in source
    assert ".padding(.top" not in capture
    assert ".padding(.bottom" not in transcript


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
