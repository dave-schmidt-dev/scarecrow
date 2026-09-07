"""Structural contracts for the compact native-Mac Capture composition."""

from pathlib import Path

MAC_SOURCE = (
    Path(__file__).resolve().parents[1]
    / "native"
    / "ScarecrowMac"
    / "ScarecrowMac.swift"
)
DESIGN_SOURCE = (
    Path(__file__).resolve().parents[1]
    / "native"
    / "ScarecrowShared"
    / "ScarecrowDesign.swift"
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


def test_capture_uses_adaptive_controls_without_dock_clearance() -> None:
    """Capture shows only useful control rows directly above the transcript."""
    source = MAC_SOURCE.read_text()
    capture = capture_section(source)
    transcript_start = source.index("    private var transcript: some View {")
    transcript_end = source.index("    private var transcriptColumnHeader")
    transcript = source[transcript_start:transcript_end]

    assert "GeometryReader" not in capture
    primary_row_start = capture.index("HStack(alignment: .center, spacing: 12)")
    primary_row_end = capture.index(
        "                if model.canStop && model.runtimeState != .processing",
        primary_row_start,
    )
    primary_row = capture[primary_row_start:primary_row_end]
    status_start = capture.index(
        "                if case .degraded = model.connectionState", primary_row_end
    )
    assert status_start > primary_row_end
    assert ".frame(maxWidth: .infinity" in primary_row
    assert "captureUtilityStrip" in primary_row
    assert "recordingRail" in primary_row
    assert "audioControlStrip" not in primary_row
    assert primary_row.count("recordingRail") == 1
    assert "if model.canStop && model.runtimeState != .processing" in capture
    assert capture.count("audioControlStrip") == 1
    assert (
        ".safeAreaInset(edge: .bottom, spacing: 0) { Color.clear.frame(height: 0) }"
        in capture
    )
    compact_recording_group = (
        "recordingRail\n                        .fixedSize(horizontal: true"
    )
    assert compact_recording_group in primary_row
    assert primary_row.count("Divider().frame(height: 52)") == 1
    assert "captureWideDockMinimumWidth" not in source
    assert "captureRecordingDockClearance" not in source
    assert "captureTelemetryDockClearance" not in source
    assert ".padding(.top" not in capture
    assert ".padding(.bottom" not in transcript


def test_navigation_and_audio_controls_adapt_to_available_space() -> None:
    """Destinations live in a collapsible sidebar; audio controls can wrap."""
    source = MAC_SOURCE.read_text()
    capture = capture_section(source)

    # The sidebar is hand-rolled rather than a NavigationSplitView: the window
    # hides its title bar, so the split view's own toggle has nowhere to live,
    # and reintroducing it is what previously cost the window buttons.
    assert "NavigationSplitView" not in source
    assert "NavigationSplitViewVisibility" not in source
    assert ".toolbar(removing: .sidebarToggle)" not in source
    # Hiding .windowToolbar removes the whole titlebar container on macOS, and
    # the standard close/minimize/zoom buttons live in it. The owner rejected a
    # window with no window buttons, so the shell must not hide it.
    assert ".toolbar(.hidden, for: .windowToolbar)" not in source
    assert "private var destinationSwitcher: some View" in source
    switcher_start = source.index("    private var destinationSwitcher: some View")
    switcher_end = source.index("    private var sidebarToggle: some View")
    switcher = source[switcher_start:switcher_end]
    assert "Spacer(minLength: 24)" not in switcher
    # Brand on the left, recorder status on the right. The destination capsules
    # that used to sit between them moved into the sidebar.
    assert switcher.count(".frame(maxWidth: .infinity") == 2
    assert "ForEach(Self.availableDestinations)" not in switcher
    assert "sidebarToggle" in switcher
    assert 'accessibilityIdentifier("scarecrow.header.destination")' in switcher
    assert 'Image("BrandMark")' in switcher
    assert ".frame(width: 36, height: 36)" in switcher
    assert ".font(.system(.title2, design: .default, weight: .bold))" in switcher
    assert ".font(.system(.body, design: .default, weight: .semibold))" in switcher
    assert ".font(.system(.caption, design: .monospaced, weight: .bold))" in switcher
    assert 'accessibilityIdentifier("scarecrow.header.recorderStatus")' in switcher
    assert ".windowStyle(.hiddenTitleBar)" in source
    shell_root = source[
        source.index("    public var body: some View {") : source.index(
            "    private var destinationSwitcher",
            source.index("    public var body: some View {"),
        )
    ]
    assert ".ignoresSafeArea(.container, edges: .top)" in shell_root
    assert ".toolbar(.hidden, for: .windowToolbar)" not in shell_root
    # Content stays flush to the top, so the header reserves the top-left corner
    # for the traffic lights rather than painting its brand mark under them.
    assert "static let trafficLightInset: CGFloat = 78" in source
    assert "Spacer(minLength: ScarecrowMacContentView.trafficLightInset)" in switcher
    assert ": ScarecrowMacContentView.trafficLightInset + 30" in switcher
    assert ".animation(.easeInOut(duration: 0.22), value: sidebarExpanded)" in switcher
    assert ".padding(.horizontal, 16)" not in switcher
    assert ".padding(.top, -" not in source
    assert "List(ScarecrowDesign.Destination.allCases" not in source

    # The sidebar itself: collapsed by default so the capture screen keeps the
    # width it was given when the split view came out, remembered across
    # launches, and reachable from a toggle in the header.
    assert '@AppStorage("ScarecrowMacSidebarExpanded")' in source
    assert "private var sidebarExpanded = false" in source
    assert "static let sidebarWidth: CGFloat = 208" in source
    sidebar_start = source.index("    private var destinationSidebar: some View")
    sidebar_end = source.index("    private var currentDestination:")
    sidebar = source[sidebar_start:sidebar_end]
    assert "ForEach(Self.availableDestinations)" in sidebar
    assert ".frame(width: Self.sidebarWidth, alignment: .topLeading)" in sidebar
    assert "accessibilityIdentifier(destination.navigationIdentifier)" in sidebar
    assert 'accessibilityIdentifier("scarecrow.sidebar")' in sidebar
    toggle_start = source.index("    private var sidebarToggle: some View")
    toggle = source[toggle_start : source.index("    private var destinationSidebar")]
    assert "sidebarExpanded.toggle()" in toggle
    assert 'accessibilityIdentifier("scarecrow.header.sidebarToggle")' in toggle
    shell = source[
        source.index("    public var body: some View {") : source.index(
            "    private var destinationSwitcher",
            source.index("    public var body: some View {"),
        )
    ]
    assert "if sidebarExpanded {" not in shell
    assert "destinationSidebar" in shell
    assert ".frame(width: Self.sidebarWidth + 1)" in shell
    assert "width: sidebarExpanded ? Self.sidebarWidth + 1 : 0" in shell
    assert ".offset(x: sidebarExpanded ? 0 : -Self.sidebarWidth)" in shell
    assert ".accessibilityHidden(!sidebarExpanded)" in shell
    assert "ViewThatFits(in: .horizontal)" in source
    assert "VStack(spacing: 6)" in source
    assert capture.index("captureUtilityStrip") < capture.index("transcript")


def test_settings_use_an_adaptive_desktop_grid() -> None:
    """Settings fill desktop width and collapse to fewer columns when needed."""
    source = MAC_SOURCE.read_text()
    start = source.index("    private var settingsScreen: some View")
    end = source.index("    @ViewBuilder", start)
    settings = source[start:end]

    assert "LazyVGrid(" in settings
    assert ".adaptive(minimum: 380, maximum: 660)" in settings
    assert "Self.settingsContentMaxWidth * 3" in settings
    assert ".frame(maxWidth: .infinity, alignment: .leading)" in settings
    assert "VStack(alignment: .leading, spacing: 18)" not in settings


def test_idle_start_is_primary_and_active_control_is_compact() -> None:
    """Start dominates the idle rail, then collapses once capture begins."""
    source = MAC_SOURCE.read_text()
    start = source.index("    private func recordingControl")
    end = source.index("    private var recordingsScreen", start)
    control = source[start:end]

    # The ring is Start/Pause/Resume and never Stop (row 0p), so "idle" is now
    # the resolved ring action rather than the absence of a stoppable session.
    assert "let isIdleStart = action == .start" in control
    assert "let controlDiameter: CGFloat = isIdleStart ? 112 : 64" in control
    assert ".frame(width: controlDiameter, height: controlDiameter)" in control
    assert ".animation(.easeInOut(duration: 0.2), value: isIdleStart)" in control
    assert ".system(size:" not in control
    assert ".system(.headline, design: .default, weight: .bold)" in control


def test_idle_capture_control_labels_do_not_use_caption_type() -> None:
    """Every always-visible Capture control label has an explicit readable size."""
    source = MAC_SOURCE.read_text()
    utility_start = source.index("    private var captureUtilityStrip")
    utility_end = source.index("    private var audioControlStrip", utility_start)
    utility = source[utility_start:utility_end]
    gauge_start = source.index("    private func levelGauge")
    gauge_end = source.index("    private func annotationEditorSheet", gauge_start)
    gauge = source[gauge_start:gauge_end]

    assert ".font(.caption)" not in utility
    assert ".font(.caption2)" not in utility
    assert ".font(.caption2)" not in gauge
    assert (
        ".font(.system(.headline, design: .monospaced, weight: .semibold))" in utility
    )
    assert ".font(.system(.body, design: .default, weight: .medium))" in utility
    annotation_font = ".font(.system(.body, design: .default, weight: .semibold))"
    assert utility.count(annotation_font) == 1
    assert ".font(.system(.body, design: .default, weight: .semibold))" in gauge
    assert ".lineLimit(1)" in gauge
    assert ".fixedSize(horizontal: true, vertical: false)" in gauge
    assert ".frame(minWidth: 96)" in gauge

    assert "ViewThatFits(in: .horizontal)" in utility
    assert "VStack(alignment: .leading, spacing: 8)" in utility

    design = DESIGN_SOURCE.read_text()
    rail_start = design.index("public struct ScarecrowRecordingRail")
    rail = design[rail_start:]
    assert ".font(.system(size:" not in rail


def test_text_size_is_persisted_and_applied_once_for_every_destination() -> None:
    """One Settings choice drives Dynamic Type for the complete Mac shell."""
    source = MAC_SOURCE.read_text()

    assert 'public static let userDefaultsKey = "ScarecrowMacTextSize"' in source
    assert "public static let defaultChoice = ScarecrowMacTextSize.large" in source
    assert "case .large: return .xxLarge" in source
    assert "@AppStorage(ScarecrowMacTextSize.userDefaultsKey)" in source
    assert source.count(".dynamicTypeSize(") == 1
    assert ".dynamicTypeSize(textSize.dynamicTypeSize)" in source
    assert 'Picker("Text size", selection: $textSizeRawValue)' in source
    assert 'accessibilityIdentifier("scarecrow.settings.textSize")' in source


def test_annotation_editors_say_what_they_are_for_and_show_what_was_saved() -> None:
    """Each editor carries purpose, prompt, format and this session's entries.

    The owner opened Context, Task, Speakers and Notes and got an unlabelled
    text box in every case, with no way to tell them apart or to see that an
    earlier save had landed.
    """
    source = MAC_SOURCE.read_text()
    annotation = annotation_section(source)

    # Purpose, prompt and saved-entry label exist for every editor, so no case
    # can be added later without copy.
    for field in (
        "var purpose: String",
        "var prompt: String",
        "var savedLabel: String",
    ):
        assert field in annotation
        block = annotation[annotation.index(field) :]
        block = block[: block.index("\n    }")]
        for case in (".context", ".task", ".speakers", ".notes", ".name"):
            assert f"case {case}:" in block or f"case {case}," in block

    # Speakers is the only field with a grammar, and the hint states it. The
    # parser itself stays in scarecrow/diarizer.py -- the confirmation the owner
    # reads comes back on the event lane, from the code that will diarize.
    assert "var formatHint: String?" in annotation
    assert "mic:Dave sys:Mike,Justin" in annotation
    assert 'accessibilityIdentifier("scarecrow.annotation.formatHint")' in annotation

    sheet_start = source.index("    private func annotationEditorSheet(")
    sheet_end = source.index("    private func annotationHistory(")
    sheet = source[sheet_start:sheet_end]
    assert "model.savedAnnotations.filter { $0.command == editor.command }" in sheet
    assert 'accessibilityIdentifier("scarecrow.annotation.purpose")' in sheet
    assert 'accessibilityIdentifier("scarecrow.annotation.count")' in sheet
    assert "annotationHistory(editor, saved: saved)" in sheet
    # TextEditor has no placeholder of its own; the overlay is what stops it
    # rendering as an empty box.
    assert "if isDraftEmpty {" in sheet
    assert "Text(editor.prompt)" in sheet

    history_start = source.index("    private func annotationHistory(")
    history = source[history_start : source.index("    private func annotationDraft(")]
    assert 'Text("Nothing saved yet this session.")' in history
    assert "ForEach(saved.reversed())" in history
    assert 'Text(entry.text.isEmpty ? "moment flagged" : entry.text)' in history

    # The store itself: appended only on a confirmed save, cleared with the
    # transcript so one session never shows another's entries.
    assert "public struct ScarecrowMacSavedAnnotation" in source
    assert "var savedAnnotations: [ScarecrowMacSavedAnnotation] = []" in source
    assert "transcriptLines = []\n        savedAnnotations = []" in source
    appended = (
        "savedAnnotations.append(\n"
        "                    .init(command: kind.command, text: payloadValue,"
        " elapsed: elapsed))"
    )
    assert appended in source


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
    # The placeholder moved onto the editor enum, where every field's prompt now
    # lives, so an empty box says what belongs in it.
    assert 'case .name: return "Session name (optional)"' in annotation
    assert (
        "TextField(editor.prompt, text: annotationBinding(for: editor))" in annotation
    )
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
    # Awaited, not fire-and-forget: the saved-annotation record is written only
    # once the recorder has taken the name.
    assert 'try await bridge.send(command: "name", payload: ["text": value])' in source


def test_annotation_editors_use_readable_dynamic_body_text_and_editor_origin() -> None:
    """Input text and its placeholder share a readable font and first-line origin."""
    source = MAC_SOURCE.read_text()
    sheet_start = source.index("    private func annotationEditorSheet(")
    sheet_end = source.index("    private func annotationHistory(")
    sheet = source[sheet_start:sheet_end]

    body_font = ".font(ScarecrowDesign.Typography.body)"
    assert sheet.count(body_font) == 3
    assert (
        "TextField(editor.prompt, text: annotationBinding(for: editor))\n"
        f"                    {body_font}"
    ) in sheet
    assert (
        "TextEditor(text: annotationBinding(for: editor))\n"
        f"                    {body_font}"
    ) in sheet
    assert (
        f"Text(editor.prompt)\n                                {body_font}"
    ) in sheet

    placeholder = sheet[sheet.index("Text(editor.prompt)") :]
    placeholder = placeholder[: placeholder.index(".allowsHitTesting(false)")]
    assert ".padding(.horizontal, 5)" in placeholder
    assert ".padding(.top, 0)" in placeholder
    assert ".padding(.vertical, 8)" not in placeholder
