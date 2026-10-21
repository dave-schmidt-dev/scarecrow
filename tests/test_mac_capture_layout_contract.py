"""Structural contracts for the compact native-Mac Capture composition."""

import re
from pathlib import Path

from tests.mac_source import capture_section, mac_source

DESIGN_SOURCE = (
    Path(__file__).resolve().parents[1]
    / "native"
    / "ScarecrowShared"
    / "ScarecrowDesign.swift"
)


def test_capture_uses_adaptive_controls_without_dock_clearance() -> None:
    """Capture shows only useful control rows directly above the transcript."""
    source = mac_source()
    capture = capture_section(source)
    transcript_start = source.index("    var transcript: some View {")
    transcript_end = source.index("    private func scrollTranscriptToLatest")
    transcript = source[transcript_start:transcript_end]

    assert "GeometryReader" not in capture
    controls_start = capture.index("    private var captureControlRow: some View")
    controls_end = capture.index("    private var recordingRail", controls_start)
    primary_row = capture[controls_start:controls_end]
    assert ".frame(maxWidth: .infinity" in primary_row
    assert "captureUtilityStrip" in primary_row
    assert "recordingRail" in primary_row
    assert "audioControlStrip" not in primary_row
    # The ring uses a state-independent metrics row; annotation fitting cannot
    # push it around when Process/Discard appear.
    assert primary_row.index("recordingRail") < primary_row.index("captureUtilityStrip")
    assert "captureLayout.controlsComposition" not in primary_row
    assert primary_row.index("captureAnnotationStrip") < primary_row.index(
        "recordingRail"
    )
    assert "captureMetricsStrip\n                    .fixedSize" in primary_row
    assert primary_row.index("recordingTerminalActions") < primary_row.index(
        "recordingRail"
    )
    rail_start = capture.index("    private var recordingRail: some View")
    rail_end = capture.index("    var recordingTerminalActions", rail_start)
    rail = capture[rail_start:rail_end]
    ring = 'recordingControl(accessibilityIdentifier: "scarecrow.captureRing")'
    assert "ViewThatFits(in: .horizontal)" in rail
    assert rail.count(ring) == 2
    assert rail.index("captureMetricsStrip") < rail.index(ring)
    assert "recordingTerminalActions" not in rail
    assert "Spacer(minLength: 0)" in rail
    assert 'accessibilityIdentifier("recording-rail")' in rail
    actions_end = capture.index("    private var captureRingAction", rail_end)
    actions = capture[rail_end:actions_end]
    assert ".accessibilityElement(children: .contain)" in actions
    assert 'accessibilityIdentifier("recording-actions")' in actions
    assert 'Button("Process") { model.stop() }' in actions
    assert "model.stopWithoutSummary()" in actions
    assert "model.skipProcessing()" in actions

    utility = source[
        source.index("    var captureUtilityStrip:") : source.index(
            "    var captureMetricsStrip:"
        )
    ]
    # Flat choices test full labels with actions before compact/menu controls,
    # then move terminal actions below only if neither complete row fits.
    assert utility.count("ViewThatFits(in: .horizontal)") == 1
    assert (
        utility.index("captureAnnotationRow(compact: false)")
        < utility.index("captureAnnotationRow(compact: true)")
        < utility.index("captureStackedAnnotations(menuOnly: false)")
    )
    assert utility.index("captureStackedAnnotations(menuOnly: false)") < utility.index(
        "captureStackedAnnotations(menuOnly: true)"
    )
    assert "captureActionsMenu(includesAnnotations: true)" in utility
    assert "annotationButtons(includesParticipants: !compact)" in utility
    assert "if model.canResume || model.runtimeState == .processing" in utility
    assert utility.count("recordingTerminalActions") == 2
    assert ".fixedSize(horizontal: true, vertical: false)" in utility
    buttons = source[
        source.index("    private func annotationButtons(") : source.index(
            "    var audioControlStrip:"
        )
    ]
    assert "includesParticipants || $0 != .speakers" in buttons
    assert "if !includesParticipants" in buttons
    assert 'accessibilityIdentifier("annotation-\\(category.rawValue)")' in buttons
    assert 'accessibilityIdentifier("capture-actions.participants")' in buttons
    assert 'accessibilityIdentifier("capture-actions.menu")' in buttons
    assert "openAnnotationPane(category)" in buttons
    assert "openAnnotationPane(.speakers)" in buttons
    assert ".fixedSize(horizontal: true, vertical: false)" in buttons
    audio_gate = capture[
        capture.index("if model.canStop ||") : capture.index("audioControlStrip")
    ]
    assert "model.connectionState == .connected" in audio_gate
    # The inactive-state whitelist keeps processing excluded from pre-Start Audio.
    assert "[.idle, .stopped, .discarded].contains(model.runtimeState)" in audio_gate
    assert (
        "model.supportsCapturePreferences || model.canSendMute || "
        "model.canSendLegacyGain" in audio_gate
    )
    assert capture.count("audioControlStrip") == 1
    assert (
        ".safeAreaInset(edge: .bottom, spacing: 0) { Color.clear.frame(height: 0) }"
        in capture
    )
    assert "captureWideDockMinimumWidth" not in source
    assert "captureRecordingDockClearance" not in source
    assert "captureTelemetryDockClearance" not in source
    assert ".padding(.top" not in capture
    assert ".padding(.bottom" not in transcript


def test_pane_open_capture_has_width_driven_reachable_compositions() -> None:
    """Fitting uses the real workspace proposal while preserving its reading floor."""
    source = mac_source()
    capture = capture_section(source)

    layout_start = source.index("    static let captureAnnotationButtonMinimumWidth")
    layout_end = source.index("    /// The stored width resolved", layout_start)
    layout = source[layout_start:layout_end]
    screen_start = capture.index("    var captureScreen: some View")
    screen_end = capture.index("    private var captureWorkspace", screen_start)
    screen = capture[screen_start:screen_end]
    controls_start = capture.index("    private var captureControlRow: some View")
    controls_end = capture.index("    private var recordingRail", controls_start)
    controls = capture[controls_start:controls_end]

    root_start = source.index("    public var body: some View {")
    root_end = source.index("    var sidebarResizeHandle", root_start)
    root = source[root_start:root_end]
    # This regression used to measure after the intrinsic child tree had laid
    # out, allowing a 1150pt window to report a wide enough width for a pane.
    assert "GeometryReader { geometry in" in root
    assert (
        "let proposedWidth = Self.captureContentWidth("
        "windowProposal: geometry.size.width)" in root
    )
    assert ".frame(\n                width: proposedWidth," in root
    assert ".clipped()" in root
    assert "ScarecrowContentWidthKey" not in source
    assert (
        "public static func captureContentWidth(windowProposal: CGFloat) -> CGFloat"
        in source
    )
    assert "max(0, windowProposal)" in source
    assert "windowWidth: captureContentWidth" in source
    assert "sidebarWidth: resolvedSidebarWidth + 1" in source
    assert (
        "windowWidth - sidebarWidth - 1 - liveSummaryHandleWidth - captureMinimumWidth"
        in layout
    )
    assert "CaptureLayout" not in source
    assert "controlsComposition" not in source
    assert "horizontalCaptureControlsMinimumWidth" not in source
    assert "captureWorkspace" in screen
    assert "annotationPaneView" not in screen
    assert "captureLayout.controlsComposition" not in controls
    assert controls.count("recordingRail") == 1
    assert controls.count("captureUtilityStrip") == 1
    assert ".animation(" not in screen

    detail_start = source.index("    private func annotationDetail")
    detail_end = source.index("    func openAnnotationPane", detail_start)
    detail = source[detail_start:detail_end]
    editor_start = source.index("    func annotationEditor")
    editor_end = source.index("    private func annotationDetail", editor_start)
    editor = source[editor_start:editor_end]
    assert "annotationDetail(category)" in editor
    assert detail.count(".fixedSize(horizontal: false, vertical: true)") >= 2
    assert detail.count(".frame(maxWidth: .infinity, alignment: .leading)") >= 2


def test_mac_controls_and_stacks_use_scarecrow_tokens() -> None:
    """Mac controls keep the warm treatment and the shared layout rhythm."""
    source = mac_source()

    assert not re.search(r"\.buttonStyle\(\.(?:bordered|borderedProminent)\)", source)

    transcript_start = source.index('Text("LIVE TRANSCRIPT")')
    transcript_end = source.index(
        "            if let warning = model.transcriptFormatWarning", transcript_start
    )
    transcript_heading = source[transcript_start:transcript_end]
    assert ".scarecrowFont(ScarecrowFont.label)" in transcript_heading
    assert ".foregroundStyle(Color.scarecrowTextPrimary)" in transcript_heading
    assert "ScarecrowFont.eyebrow" not in transcript_heading
    assert "Color.scarecrowTextMuted" not in transcript_heading
    punctuation_notice = source[
        transcript_end : source.index("ZStack(alignment: .bottom)", transcript_end)
    ]
    assert "Text(warning).scarecrowFont(.caption)" in punctuation_notice
    assert "Color.scarecrowTextMuted" in punctuation_notice
    assert "scarecrow.capture.punctuationNotice" in punctuation_notice

    # Nonzero SwiftUI stack and grid spacing must use the shared rhythm. Zero
    # remains deliberate where views need to join without a visible gap.
    assert not re.search(r"\b(?:horizontal|vertical)?[Ss]pacing:\s*(?!0\b)\d", source)

    # These named values are precise transcript and meter geometry, not layout
    # rhythm. Their call sites make the exception auditable.
    assert "static let transcriptRowSpacing: CGFloat = 3" in source
    assert "verticalSpacing: Self.transcriptRowSpacing" in source
    assert "private static let segmentSpacing: CGFloat = 2" in source
    assert "HStack(spacing: Self.segmentSpacing)" in source


def test_sidebar_resize_drag_cannot_fight_itself() -> None:
    """The 2026-09-18 owner run: dragging the divider made the sidebar shake.

    Two feedback loops, both of which this pins. The width resolver snapped to
    the icon rail the moment the width crossed below the label threshold, so a
    live drag jumped the sidebar out from under the cursor and the next delta
    bounced it back. And the gesture read its translation in the local space of
    the very handle it was moving, so the view sliding under a stationary
    cursor distorted the following frame's translation.
    """
    source = mac_source()
    handle_start = source.index("    var sidebarResizeHandle: some View")
    handle_end = source.index("    private func setSidebarHandleCursor")
    handle = source[handle_start:handle_end]

    # A drag must not be measured against a space that moves with the drag.
    assert "DragGesture(minimumDistance: 1, coordinateSpace: .global)" in handle
    # Snapping is a release action, never a mid-gesture one. The decisions are
    # pure functions pinned by ScarecrowSidebarResizeTests; here we pin only
    # that the gesture routes through them.
    assert "sidebarDragWidth = Self.liveSidebarDragWidth(" in handle
    assert "storedSidebarWidth" not in handle.split(".onEnded")[0]
    assert "Self.releasedSidebarWidth(finished: finished)" in handle

    # The live width wins over the snapped resolver while a drag is in flight.
    resolver_start = source.index("    var resolvedSidebarWidth: CGFloat {")
    resolver_end = source.index("    var showsSidebarLabels")
    resolver = source[resolver_start:resolver_end]
    assert "Self.drawnSidebarWidth(" in resolver
    assert "dragging: sidebarDragWidth" in resolver


def test_sidebar_resize_cursor_is_balanced() -> None:
    """An unmatched NSCursor.push leaves the resize cursor stuck window-wide.

    Hiding the sidebar while the pointer rests on the handle stops the
    container hit-testing before SwiftUI reports the hover exit, so the pop
    that would balance the push never arrives on its own.
    """
    source = mac_source()
    helper_start = source.index("    private func setSidebarHandleCursor")
    helper_end = source.index("    /// Capture, Recordings and Settings")
    helper = source[helper_start:helper_end]
    assert "guard active != isHoveringSidebarHandle else { return }" in helper
    assert helper.count("NSCursor.resizeLeftRight.push()") == 1
    assert helper.count("NSCursor.pop()") == 1

    handle_start = source.index("    var sidebarResizeHandle: some View")
    handle = source[handle_start:helper_start]
    # Every path that ends a hover releases the cursor, not just the exit event.
    assert ".onDisappear { setSidebarHandleCursor(active: false) }" in handle
    assert "NSCursor" not in handle


def test_navigation_and_audio_controls_adapt_to_available_space() -> None:
    """Destinations live in a collapsible sidebar; audio controls can wrap."""
    source = mac_source()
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
    assert "var destinationSwitcher: some View" in source
    switcher_start = source.index("    var destinationSwitcher: some View")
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
    assert (
        ".scarecrowFont(.system(.title2, design: .default, weight: .bold))" in switcher
    )
    assert (
        ".scarecrowFont(.system(.body, design: .default, weight: .semibold))"
        in switcher
    )
    assert (
        ".scarecrowFont(.system(.caption, design: .monospaced, weight: .bold))"
        in switcher
    )
    assert 'accessibilityIdentifier("scarecrow.header.recorderStatus")' in switcher
    assert ".windowStyle(.hiddenTitleBar)" in source
    shell_root = source[
        source.index("    public var body: some View {") : source.index(
            "    var destinationSwitcher",
            source.index("    public var body: some View {"),
        )
    ]
    assert ".ignoresSafeArea(.container, edges: .top)" in shell_root
    assert ".toolbar(.hidden, for: .windowToolbar)" not in shell_root
    # Content stays flush to the top, so the header reserves the top-left corner
    # for the traffic lights rather than painting its brand mark under them.
    assert "static let trafficLightInset: CGFloat = 78" in source
    assert "Spacer(minLength: ScarecrowMacContentView.trafficLightInset)" in switcher
    # The sidebar is drag-resizable, so these track the resolved width
    # rather than the fixed 208pt constant; the header's leading column
    # keeps the traffic-light clearance whenever labels are not shown.
    # Leading, so the toggle stays beside the traffic lights at every
    # sidebar width instead of riding the sidebar's right edge.
    assert "width: sidebarHeaderColumnWidth, alignment: .leading" in switcher
    assert "ScarecrowMacContentView.trafficLightInset + 30" in source
    assert (
        ".animation(ScarecrowDesign.Motion.sidebar(reduceMotion: reduceMotion), "
        "value: resolvedSidebarWidth)"
    ) in switcher
    assert ".padding(.horizontal, 16)" not in switcher
    assert ".padding(.top, -" not in source
    assert "List(ScarecrowDesign.Destination.allCases" not in source

    # The sidebar itself: collapsed by default so the capture screen keeps the
    # width it was given when the split view came out, remembered across
    # launches, and reachable from a toggle in the header.
    assert '@AppStorage("ScarecrowMacSidebarLabeledWidth")' in source
    assert "sidebarExpanded" not in source
    assert "static let sidebarWidth: CGFloat = 208" in source
    sidebar_start = source.index("    var destinationSidebar: some View")
    sidebar_end = source.index("    private var currentDestination:")
    sidebar = source[sidebar_start:sidebar_end]
    assert "ForEach(Self.availableDestinations)" in sidebar
    assert ".frame(width: resolvedSidebarWidth, alignment: .topLeading)" in sidebar
    assert "accessibilityIdentifier(destination.navigationIdentifier)" in sidebar
    assert 'accessibilityIdentifier("scarecrow.sidebar")' in sidebar
    toggle_start = source.index("    private var sidebarToggle: some View")
    toggle = source[toggle_start : source.index("    var destinationSidebar")]
    assert "toggledSidebarWidth(" in toggle
    assert "Collapse to icons" in toggle
    assert "Show sidebar labels" in toggle
    assert 'accessibilityIdentifier("scarecrow.header.sidebarToggle")' in toggle
    shell = source[
        source.index("    public var body: some View {") : source.index(
            "    var destinationSwitcher",
            source.index("    public var body: some View {"),
        )
    ]
    assert "destinationSidebar" in shell
    assert ".frame(width: resolvedSidebarWidth + 1)" in shell
    # The sidebar is never hidden; the toggle only switches rail and labels.
    assert not re.search(r"\bshowsSidebar\b", source)
    assert "static func toggledSidebarWidth(" in source
    assert "static let annotationPaneCollapseThreshold" not in source
    assert "ViewThatFits(in: .horizontal)" in source
    assert "VStack(spacing: ScarecrowDesign.Spacing.s)" in source
    workspace_start = capture.index("    private var captureWorkspace")
    workspace_end = capture.index("    private var captureControlRow", workspace_start)
    workspace = capture[workspace_start:workspace_end]
    assert workspace.index("captureControlRow") < workspace.index("transcript")


def test_settings_use_an_adaptive_desktop_grid() -> None:
    """Settings fill desktop width and collapse to fewer columns when needed."""
    source = mac_source()
    start = source.index("    var settingsScreen: some View")
    end = source.index("    @ViewBuilder", start)
    settings = source[start:end]

    assert "LazyVGrid(" in settings
    assert ".adaptive(minimum: 380, maximum: 660)" in settings
    assert "Self.settingsContentMaxWidth * 3" in settings
    assert ".frame(maxWidth: .infinity, alignment: .leading)" in settings
    assert "VStack(alignment: .leading, spacing: 18)" not in settings


def test_capture_ring_keeps_a_fixed_footprint_across_runtime_states() -> None:
    """Start, Pause, and Resume use one footprint without a size bounce."""
    source = mac_source()
    start = source.index("    private func recordingControl")
    end = source.index("    var recordingsScreen", start)
    control = source[start:end]

    # The ring is Start/Pause/Resume and never Stop (row 0p), so "idle" is now
    # the resolved ring action rather than the absence of a stoppable session.
    assert "let isIdleStart = action == .start" in control
    assert "let controlDiameter = (action ?? .start).controlDiameter" in control
    assert "public var controlDiameter: CGFloat { 92 }" in source
    assert ".frame(width: controlDiameter, height: controlDiameter)" in control
    assert ".animation(.easeInOut(duration: 0.2), value: isIdleStart)" not in control
    assert ".system(size:" not in control
    assert ".system(.headline, design: .default, weight: .semibold)" in control


def test_idle_capture_control_labels_do_not_use_caption_type() -> None:
    """Every always-visible Capture control label has an explicit readable size."""
    source = mac_source()
    utility_start = source.index("    var captureUtilityStrip")
    utility_end = source.index("    var audioControlStrip", utility_start)
    utility = source[utility_start:utility_end]
    gauge_start = source.index("    func levelGauge")
    gauge_end = source.index("    func annotationEditor", gauge_start)
    gauge = source[gauge_start:gauge_end]

    assert ".scarecrowFont(.caption)" not in utility
    assert ".scarecrowFont(.caption2)" not in utility
    # The decorative gain chevron may be small; the visible text label uses
    # the explicit body font asserted below.
    assert gauge.count(".scarecrowFont(.caption2)") == 1
    assert re.search(
        r'Image\(systemName: "chevron.down"\)\s*\.scarecrowFont\(\.caption2\)', gauge
    )
    # Tokenized 2026-09-18; the token resolves to the same
    # headline/monospaced/semibold face this contract has always required.
    assert "ScarecrowFont.metricInline" in utility
    assert (
        ".scarecrowFont(.system(.body, design: .default, weight: .medium))" in utility
    )
    annotation_font = (
        ".scarecrowFont(.system(.body, design: .default, weight: .semibold))"
    )
    assert utility.count(annotation_font) == 1
    # The meter source is an icon-led, two-action control. The icon mutes and
    # the labeled meter body opens the gain choices.
    assert (
        ".scarecrowFont(.system(.body, design: .default, weight: .semibold))" in gauge
    )
    assert "Image(systemName: muted ? mutedSymbol : symbol)" in gauge
    # The gauge width grows with larger text so the gain label never truncates.
    assert "public static let gaugeWidth: CGFloat = 184" in source
    assert "gaugeScale(textScale: textScale)" in gauge
    assert ".frame(width: width, alignment: .leading)" in gauge
    assert '.accessibilityLabel("\\(label) gain")' in gauge
    assert "minWidth: width," in gauge
    assert ": 184" not in gauge
    assert "minWidth: ScarecrowDesign.Metrics.minimumHitTarget" in gauge
    assert 'identifier: "meter-mic", muted:' in utility
    assert 'identifier: "meter-system", muted:' in utility
    assert ".disabled(!model.supportsAudioControls || !model.canStop)" in gauge
    assert "micMuteControl" not in source
    assert "systemMuteControl" not in source
    assert "micGainControl" not in source
    assert "systemGainControl" not in source
    assert "flushControl" not in source

    metrics = utility[utility.index("    var captureMetricsStrip:") :]
    metrics = metrics[: metrics.index("    private var captureLevelMeters")]
    assert metrics.count("ViewThatFits(in: .horizontal)") == 1
    assert metrics.count("captureLevelMeters") == 2
    assert metrics.count("captureSessionMetrics") == 2
    assert metrics.index("HStack(") < metrics.index("VStack(")
    assert "VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s)" in utility

    design = DESIGN_SOURCE.read_text()
    rail_start = design.index("public struct ScarecrowRecordingRail")
    rail = design[rail_start:]
    assert ".font(.system(size:" not in rail
    assert ".scarecrowFont(.system(size:" not in rail


def test_text_size_is_persisted_and_applied_once_for_every_destination() -> None:
    """One persisted choice drives explicit Mac font scaling for every destination."""
    source = mac_source()

    assert 'public static let userDefaultsKey = "ScarecrowMacTextSize"' in source
    assert "public static let defaultChoice = ScarecrowMacTextSize.large" in source
    assert "case .large: return 1.2" in source
    assert "case .standard: return 1.0" in source
    assert "case .extraLarge: return 1.4" in source
    assert "@AppStorage(ScarecrowMacTextSize.userDefaultsKey)" in source
    assert ".dynamicTypeSize(textSize.dynamicTypeSize)" not in source
    assert (
        source.count(".environment(\\.scarecrowTextScale, textSize.scaleFactor)") == 1
    )
    assert ".scarecrowFont(.body)" in source
    # A segmented Picker paints the system accent; the choices are a
    # tokenized button row that marks the active one as selected.
    assert ".pickerStyle(.segmented)" not in source
    assert "Button(option.title) { textSizeRawValue = option.rawValue }" in source
    assert "textSizeRawValue == option.rawValue" in source
    assert 'accessibilityIdentifier("scarecrow.settings.textSize")' in source


def test_recording_artifacts_do_not_paint_the_system_link_colour():
    """`.link` and a bare `Link` both render system blue, the one colour the
    warm palette does not contain. Artifact chips carry accent text instead."""
    source = mac_source()

    assert ".buttonStyle(.link)" not in source
    assert "struct ScarecrowMacArtifactChipStyle: ButtonStyle" in source
    assert source.count(".buttonStyle(ScarecrowMacArtifactChipStyle())") >= 2
    assert "foregroundStyle(Color.scarecrowAccent)" in source


def test_recording_rows_lead_with_the_date_and_keep_the_session_key():
    """The folder name is the session's lookup key for `recoverProcessing` and
    for Finder, so it survives below the headline rather than replacing it."""
    source = mac_source()

    headline = source.index("private static func recordingHeadline")
    subtitle = source.index("private static func recordingSubtitle")
    block = source[headline : subtitle + 400]

    assert "row.displayTitle ?? row.recordedAt.formatted" in block
    fallback = "guard row.displayTitle != nil else"
    assert f"{fallback} {{ return row.canonicalDirectoryName }}" in block
    assert "Text(Self.recordingHeadline(row))" in source
    assert "Text(Self.recordingSubtitle(row))" in source


def test_recording_list_uses_a_tighter_card_than_the_capture_surface():
    """149 recordings at the standard 16pt card inset show six at a time."""
    source = mac_source()
    design = DESIGN_SOURCE
    shared = design.read_text()

    card_init = "public init(\n        padding: Double = "
    assert f"{card_init}ScarecrowDesign.Metrics.standardPadding," in shared
    assert "ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m)" in source
    assert "LazyVStack(spacing: ScarecrowDesign.Spacing.s)" in source


def test_artifact_chip_hover_state_lives_in_a_view():
    """A ButtonStyle is not in the view graph, so `@State` on the style itself
    has no storage to attach to and the hover would never redraw."""
    source = mac_source()

    start = source.index("struct ScarecrowMacArtifactChipStyle")
    style = source[start : source.index("struct ScarecrowSettingsRowStyle")]

    assert "private struct Chip: View" in style
    assert "@State private var isHovering = false" in style
    assert style.index("private struct Chip: View") < style.index(
        "@State private var isHovering"
    )


def test_live_transcript_pane_is_unframed_and_full_width() -> None:
    """Live Transcript is an unframed, full-width capture workspace."""
    source = mac_source()

    transcript_start = source.index("    var transcript: some View {")
    transcript_end = source.index("    private func scrollTranscriptToLatest")
    transcript = source[transcript_start:transcript_end]

    # Live transcript is unframed: no ScarecrowSessionCard wrapping it.
    assert "ScarecrowSessionCard" not in transcript
    # Keep text clear of the sidebar divider.
    assert (
        ".padding(.horizontal, ScarecrowDesign.Spacing.m)" in transcript
        or ".padding(.horizontal, 12)" in transcript
    )
    assert ".frame(maxWidth: .infinity, maxHeight: .infinity)" in transcript

    workspace_start = source.index("    private var captureWorkspace: some View {")
    workspace_end = source.index("    private var recordingRail: some View {")
    workspace = source[workspace_start:workspace_end]

    # No exterior top gutter separating utility card and transcript workspace.
    assert "VStack(alignment: .leading, spacing: 0)" in workspace
    # No exterior horizontal gutter on the lower transcript workspace.
    transcript_frame = (
        "transcript\n                        .frame(maxHeight: .infinity)"
    )
    lower_workspace = workspace[workspace.index(transcript_frame) :]
    assert ".padding(.horizontal" not in lower_workspace


def test_live_transcript_follow_footer_sits_outside_scroll_view() -> None:
    source = mac_source()
    transcript_start = source.index("    var transcript: some View {")
    transcript_end = source.index("    private func scrollTranscriptToLatest")
    transcript = source[transcript_start:transcript_end]

    scroll_reader = transcript.index("ScrollViewReader { proxy in")
    scroll_view = transcript.index("ScrollView {", scroll_reader)
    follow_footer = transcript.index(
        "VStack(alignment: .trailing, spacing: ScarecrowDesign.Spacing.s)", scroll_view
    )
    assert scroll_view < follow_footer
    assert ".safeAreaInset(edge: .bottom" not in transcript


def test_live_transcript_follow_observes_every_append_revision() -> None:
    """Retention trimming cannot suppress the follow and timing observation hook."""
    source = mac_source()
    transcript_start = source.index("    var transcript: some View {")
    transcript_end = source.index(
        "    private func scrollTranscriptToLatest", transcript_start
    )
    transcript = source[transcript_start:transcript_end]

    assert "@Published public internal(set) var transcriptAppendRevision" in source
    assert "transcriptAppendRevision += 1" in source
    assert ".onChange(of: model.transcriptAppendRevision)" in transcript
    assert "recordTranscriptAppendRevisionObserved" in transcript
    assert ".onChange(of: model.transcriptLines.count)" not in transcript


def test_annotation_editor_is_a_popover_not_a_bottom_pane() -> None:
    """Metadata controls use one popover on the shared Capture row, never a
    transcript-docked pane; the popover closes on save and on dismissal.
    """
    source = mac_source()
    transcript_start = source.index("    var transcript: some View {")
    transcript_end = source.index(
        "    private func scrollTranscriptToLatest", transcript_start
    )
    transcript = source[transcript_start:transcript_end]
    assert "annotationEditor" not in transcript
    assert "scarecrow.mac.inlineAnnotationEditor" not in source

    controls_start = source.index("    private var captureControlRow: some View")
    controls_end = source.index("    private var recordingRail", controls_start)
    controls = source[controls_start:controls_end]
    utility_start = source.index("    var captureUtilityStrip: some View")
    utility_end = source.index("    var audioControlStrip", utility_start)
    utility = source[utility_start:utility_end]
    strip_start = source.index("    private func annotationButtons(")
    strip = source[strip_start:utility_end]

    presenter = ".popover(isPresented: annotationPopoverBinding, arrowEdge: .bottom)"
    assert source.count(presenter) == 1
    assert controls.count(presenter) == 1
    assert (
        "        }\n        .popover(isPresented: annotationPopoverBinding" in controls
    )
    assert "annotationEditor(category)" in controls
    assert ".frame(width: 380)" in controls
    assert presenter not in utility
    assert presenter not in strip
    assert ".popover(" not in strip

    binding_start = source.index("    var annotationPopoverBinding")
    binding = source[binding_start : source.index("    private func annotationDetail")]
    assert "annotationPane.selectedCategory != nil" in binding
    assert "annotationPane.close()" in binding
    # Successful save closes the pane, and with it the popover.
    save = source[source.index("    func saveAnnotation") :]
    assert save.count("annotationPane.close()") >= 2


def test_native_audio_popover_uses_one_entry_and_authoritative_owner() -> None:
    """Audio controls stay truthful, styled, bounded, and bound to the dock VM."""
    source = mac_source()
    audio_path = (
        Path(__file__).resolve().parents[1]
        / "native"
        / "ScarecrowMac"
        / "Views"
        / "ScarecrowMacContentView+AudioControls.swift"
    )
    audio = audio_path.read_text(encoding="utf-8")
    layout = source[
        source.index("    var audioControlStrip") : source.index(
            "    /// Leading clearance"
        )
    ]
    assert "audioControlsEntry" in layout
    assert "inputControl" not in layout
    assert source.count('Label("Audio", systemImage: "slider.horizontal.3")') == 1
    assert ".popover(isPresented: $model.showsAudioControls)" in source
    assert "ScarecrowCaptureAudioPopover(model: model)" in source
    assert "struct ScarecrowCaptureAudioPopover: View" in source
    assert "[ScarecrowCaptureGainPreset.low, .normal, .high]" in audio
    assert 'channel("Microphone", source: "mic", includesInputPicker: true)' in audio
    assert 'channel("System audio", source: "sys")' in audio
    assert "model.captureRoutingStatus" in audio
    assert "activeInputLabel" not in audio
    assert "model.selectRoutingMode" in audio
    assert "model.selectCaptureApp" in audio
    assert "model.supportsCapturePreferences" in audio
    assert "model.canSelectCaptureRoutingMode" in audio
    assert "scarecrow.audio.app." in audio
    assert "Desired " not in audio and "Applied: " not in audio
    assert "if model.microphonePermissionState != .allowed" in audio
    assert (
        "ScrollView {" in source[source.index("struct ScarecrowCaptureAudioPopover") :]
    )
    assert ".onExitCommand { model.showsAudioControls = false }" in source
    assert "model.switchInput(to: $0)" in source
    assert "model.setMuted(source: source" in source
    assert "model.setGain(source: source" in source
    assert "model.canSendMute" in audio and "model.canSetGain" in audio
    assert "ScarecrowDesign.Metrics.minimumHitTarget" in audio
    assert "Color.scarecrowAccent" in audio and "Color.scarecrowSurface" in audio
    assert 'symbolName: "arrow.clockwise"' in audio
    assert 'symbolName: "xmark"' in audio
    assert "accessibilityValue: muteState" in audio
    assert '"Applied gain unknown"' in audio
    assert '"Applied gain differs from selection"' in audio
    assert '"Updating gain…"' in audio
    event = source[source.index("    func apply(event:") :]
    assert event.index("consumeCaptureReply(event)") < event.index(
        "applyRuntimeState(state)"
    )
    assert "captureRequest?.failed = true" in source
    assert "captureIntent = queuedCaptureEdit" in source
    assert "func drainCaptureCommand() async" in source
    assert "await drainCaptureCommand()" in source
    assert "Selection saved; app filtering unavailable" in source


def test_legacy_recovery_admission_progress_is_visible_before_runtime_processing() -> (
    None
):
    """Native Capture exposes validation while the acknowledged runtime is idle."""
    source = mac_source()
    start = source.index("if model.isCheckingLegacyRecording {")
    end = source.index("if let progress = model.processingProgress", start)
    admission = source[start:end]
    assert 'ProgressView("Checking recording for reprocessing…")' in admission
    assert (
        'accessibilityIdentifier("scarecrow.recovery.admission-progress")' in admission
    )
    assert "runtimeState == .processing" not in admission
    assert "model.runtimeState == .processing" in source[end : end + 120]


def test_speaker_turn_row_has_chip_identifier() -> None:
    """Speaker turn row exists and carries speaker chip accessibility identifier."""
    turn_row_file = (
        Path(__file__).resolve().parents[1]
        / "native"
        / "ScarecrowMac"
        / "Views"
        / "ScarecrowSpeakerTurnRow.swift"
    )
    assert turn_row_file.exists()
    content = turn_row_file.read_text(encoding="utf-8")
    assert "scarecrow.capture.speakerChip" in content


def test_speaker_popover_file_and_identifiers() -> None:
    views = Path(__file__).resolve().parents[1] / "native" / "ScarecrowMac" / "Views"
    p = views / "ScarecrowSpeakerPopover.swift"
    assert p.exists()
    src = p.read_text(encoding="utf-8")
    for k in ("rename", "merge", "splitTurn", "splitFollowing", "undo"):
        assert f"scarecrow.speakerPopover.{k}" in src


def test_live_summary_panel_is_capture_only_and_identified() -> None:
    """The live summary rides the Capture destination path and nowhere else."""
    source = mac_source()
    assert "case .capture: captureDestination" in source
    assert source.count("captureDestination") == 2
    destination = source[source.index("    var captureDestination: some View") :]
    destination = destination[: destination.index("    var captureUtilityStrip")]
    assert "liveSummaryTrailingColumn" in destination
    assert source.count("liveSummaryTrailingColumn") == 2
    views = Path(__file__).resolve().parents[1] / "native" / "ScarecrowMac" / "Views"
    panel = (views / "ScarecrowLiveSummaryPanel.swift").read_text(encoding="utf-8")
    item_list = (views / "ScarecrowLiveSummaryItemList.swift").read_text(
        encoding="utf-8"
    )
    assert "ScarecrowLiveSummaryPanel(" in panel
    assert "NSCursor.resizeLeftRight" in panel
    assert "scarecrow.liveSummary.panel" in panel
    assert "scarecrow.liveSummary.toggle" in panel
    assert "scarecrow.liveSummary.section.\\(key)" in item_list
    assert '"live_summary_snapshot"' in source
    assert source.count('@AppStorage("ScarecrowMacLiveSummary') == 2


def test_startup_focus_targets_remain_bound_to_real_controls() -> None:
    source = mac_source()
    assert re.search(
        r"\.defaultFocus\(\s*\$captureFocusTarget,\s*"
        r"Self\.initialCaptureFocusTarget\(canStart: model\.canStart\),\s*"
        r"priority: \.automatic\)",
        source,
    )
    assert re.search(
        r"\.focused\(\$captureFocusTarget,\s*equals: \.startAction\)", source
    )
    assert "equals: Self.navigationFocusTarget(for: destination)" in source
    resize_start = source.index("    private var resizeHandle")
    resize = source[
        resize_start : source.index("    private func adjustWidth", resize_start)
    ]
    assert all(
        item in resize
        for item in (
            ".focusable(interactions: .activate)",
            ".focused($captureFocusTarget, equals: .summaryResize)",
            ".onKeyPress(.leftArrow)",
            ".onKeyPress(.rightArrow)",
            ".onKeyPress(.return)",
        )
    )
