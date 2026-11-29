"""
The adaptive shell and fixed recording-control contract (single large contract test).
"""

import re

from tests._native_mvp_contract_support import DESIGN, ROOT, ios_app_source
from tests.mac_source import mac_source
from tests.python_source import module_text


def test_native_adaptive_shell_and_fixed_recording_control_contract() -> None:
    """Both native clients expose the reviewed shell and a stable primary control."""
    design = DESIGN.read_text()
    ios = ios_app_source()
    mac = mac_source()

    for destination in ("capture", "recordings", "settings"):
        assert f"case {destination}" in design
    for removed in ("inputs", "connections"):
        assert f"case {removed}" not in design
    assert (
        'public var navigationIdentifier: String { "scarecrow.nav.\\(rawValue)" }'
        in design
    )
    assert (
        'public var pageIdentifier: String { "scarecrow.page.\\(rawValue)" }' in design
    )
    assert "public struct ScarecrowRecordingRail" in design
    assert "recordingCaptureControlDiameter: Double = 72.0" in design
    assert "idleCaptureControlDiameter: Double = 152.0" in design
    assert ".frame(width: controlDiameter, height: controlDiameter)" in design
    assert (
        '.accessibilityLabel(isRecording ? "Stop recording" : "Start recording")'
        in design
    )

    assert "TabView(selection: $selection)" in ios
    assert "ForEach(ScarecrowiOSRootDestination.allCases)" in ios
    assert ".tag(destination)" in ios
    assert "Label(destination.title, systemImage: destination.symbolName)" in ios
    assert ".tag(ScarecrowiOSRoot.more)" not in ios
    assert '"scarecrow.nav.more"' not in ios
    assert '"scarecrow.page.more"' not in ios
    assert '"scarecrow.page.connections"' not in ios
    assert ".tag(ScarecrowDesign.Destination.inputs)" not in ios
    assert ".tag(ScarecrowDesign.Destination.connections)" not in ios
    assert ".tag(ScarecrowDesign.Destination.settings)" not in ios
    assert "settingsCardTitle(.deviceAndTransfer)" in ios
    assert "settingsCardTitle(.access)" in ios
    assert 'Text("30 SEC MAX")' not in ios
    assert '.navigationTitle("Capture")' not in ios
    assert ".safeAreaInset(edge: .bottom" in ios
    assert '"scarecrow.recordingRail"' in ios
    assert 'accessibilityIdentifier: "scarecrow.captureRing"' in ios
    root_view = ios[
        ios.index("private func rootView(for destination:") : ios.index(
            "private var recordingRail"
        )
    ]
    assert "NavigationLink {" not in root_view
    assert (
        "NavigationLink {"
        in ios[ios.index("var recordingsScreen:") : ios.index("var settingsScreen:")]
    )
    capture_root = root_view[
        root_view.index("case .capture:") : root_view.index("case .recordings:")
    ]
    full_viewport_frame = (
        ".frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)"
    )
    assert full_viewport_frame in capture_root, (
        "Capture must explicitly own the full viewport while captureCard is empty "
        "in idle and successful states."
    )
    assert capture_root.index(full_viewport_frame) < capture_root.index(
        ".background(Color.scarecrowBackground"
    ), (
        "The full-viewport frame must contain Capture's background, or an empty "
        "captureCard can still leave a collapsed background strip."
    )
    assert ".safeAreaInset(edge: .bottom, spacing: 0) { captureRail }" in capture_root
    capture_rail = ios[
        ios.index("var captureRail") : ios.index("private var recordingRail")
    ]
    assert capture_rail.count("annotationActionRow") == 1
    assert capture_rail.index("annotationActionRow") < capture_rail.index(
        "recordingRail"
    )
    capture_card = ios[
        ios.index("var captureCard") : ios.index("private var audioMeterDisplay")
    ]
    assert "annotationActionRow" not in capture_card

    assert "NavigationSplitView" not in mac
    assert ".safeAreaInset(edge: .bottom" in mac
    assert "static let trafficLightControlOffset: CGFloat = -12" in mac
    assert ".offset(y: Self.trafficLightControlOffset)" in mac
    content_view = mac[
        mac.index("public struct ScarecrowMacContentView") : mac.index(
            "@main\nstruct ScarecrowMacApp"
        )
    ]
    switcher = content_view[
        content_view.index(
            "    var destinationSwitcher: some View"
        ) : content_view.index("    private var sidebarToggle: some View")
    ]
    assert switcher.count("sidebarToggle") == 1
    assert "Spacer(minLength: ScarecrowMacContentView.trafficLightInset)" in switcher
    assert ".padding(.trailing, 10)" in switcher
    # The sidebar is drag-resizable, so these track the resolved width
    # rather than the fixed 208pt constant; the header's leading column
    # keeps the traffic-light clearance whenever labels are not shown.
    # Leading, so the toggle stays beside the traffic lights at every
    # sidebar width instead of riding the sidebar's right edge.
    assert "width: sidebarHeaderColumnWidth, alignment: .leading" in switcher
    assert "ScarecrowMacContentView.trafficLightInset + 30" in mac
    assert switcher.index("sidebarToggle") < switcher.index('Image("BrandMark")')
    assert ".overlay(alignment: .leading)" in switcher
    # The header divider hides at rail width too, so no border jogs against
    # a sidebar narrower than the traffic-light clearance.
    assert ".opacity(showsSidebarLabels ? 1 : 0)" in switcher
    assert (
        ".animation(ScarecrowDesign.Motion.sidebar(reduceMotion: reduceMotion), "
        "value: resolvedSidebarWidth)"
    ) in switcher
    assert (
        "withAnimation(ScarecrowDesign.Motion.sidebar(reduceMotion: reduceMotion))"
        in content_view
    )
    shell = content_view[
        content_view.index("    public var body: some View") : content_view.index(
            "    var destinationSwitcher: some View"
        )
    ]
    assert "destinationSidebar" in shell
    assert ".frame(width: resolvedSidebarWidth + 1)" in shell
    assert ".clipped()" in shell
    assert (
        ".animation(ScarecrowDesign.Motion.sidebar(reduceMotion: reduceMotion), "
        "value: resolvedSidebarWidth)"
    ) in shell
    # Auto-collapse derives visibility rather than writing the persisted
    # preference, so the user's choice reappears once the pane closes or the
    # window widens.
    assert not re.search(r"\bshowsSidebar\b", content_view)
    assert "static func toggledSidebarWidth(" in content_view
    assert ".transition(.move(edge: .leading)" not in content_view
    assert ".frame(width: resolvedSidebarWidth, alignment: .topLeading)" in content_view
    assert '"recording-rail"' in mac
    assert 'accessibilityIdentifier: "scarecrow.captureRing"' in mac
    assert "destination.navigationIdentifier" in mac
    assert "destination.pageIdentifier" in mac
    assert "case .recordings: recordingsScreen" in mac
    assert "case .recordings: destinationScreen" not in mac
    assert (
        "static let availableDestinations = ScarecrowDesign.Destination.allCases\n"
        in mac
    )
    assert ".inputs" not in mac
    assert ".connections" not in mac
    assert "private var connectionsScreen" not in mac
    assert "private var inputsScreen" not in mac
    assert "private var header" not in mac
    app = mac[mac.index("@main\nstruct ScarecrowMacApp") :]
    assert "@StateObject private var recorder" in app
    assert "ScarecrowMacContentView(model: recorder, loadsLibraryAtLaunch: true)" in app
    assert "makeModel()" not in app
    assert "WindowGroup" not in app
    assert 'Window("Scarecrow", id: "main")' in app
    assert ".windowStyle(.hiddenTitleBar)" in app
    assert "applicationWillTerminate" in mac
    assert "applicationShouldTerminateAfterLastWindowClosed" in mac
    assert "applicationShouldHandleReopen" in mac
    assert ".onDisappear { model.disconnect() }" not in content_view
    for banned_copy in (
        'Text("FIELD SIGNAL")',
        'Text("Scarecrow Mac")',
        'Text("Local microphone and system-audio recorder")',
    ):
        assert banned_copy not in content_view
    capture_screen = content_view[
        content_view.index("var captureScreen") : content_view.index(
            "private var recordingRail"
        )
    ]
    assert "ScrollView" not in capture_screen
    assert "captureUtilityStrip" in capture_screen
    assert "if case .degraded = model.connectionState" in capture_screen
    assert capture_screen.count("recorderRecovery") == 1
    assert "model.showsConnectionProgress" in capture_screen
    assert "recorderConnectionStatus" in capture_screen
    # The mic banner and an unrelated error render side by side, never merged.
    assert (
        "if model.showsMicrophoneDeniedNotice { microphoneDeniedBanner }"
        in capture_screen
    )
    assert "if let error = model.errorMessage" in capture_screen
    assert "recorderActionError(error)" in capture_screen
    assert 'accessibilityIdentifier("scarecrow.recorder.action-error")' in content_view
    assert "model.annotationNotice" in capture_screen
    assert "annotationStatusNotice" in capture_screen
    assert ".frame(maxHeight: .infinity)" in capture_screen
    workspace = capture_screen[
        capture_screen.index("private var captureWorkspace") : capture_screen.index(
            "private var captureControlRow"
        )
    ]
    controls = capture_screen[capture_screen.index("private var captureControlRow") :]
    assert workspace.index("captureControlRow") < workspace.index("transcript")
    assert "captureUtilityStrip" in controls
    assert "private var recorderStatusCard" not in content_view
    settings_screen = content_view[
        content_view.index("var settingsScreen") : content_view.index(
            "private func settingsCard(for"
        )
    ]
    assert "recorderRecovery" not in settings_screen
    assert "model.errorMessage" not in settings_screen
    assert "ScarecrowSettingsSectionNavigation(" in settings_screen
    assert "deviceAndTransferCard" in content_view
    assert "recordingsSettingsCard" in content_view
    assert "accessCard" in content_view
    assert "model.errorMessage" in content_view
    assert "model.connectionState" in content_view
    assert "private var deviceAndTransferCard" in mac
    assert "Paired iPhone" in mac
    assert "Last direct contact" in mac
    assert "Label {" in mac
    assert "Text(destination.title)" in mac
    assert mac.count("destinationSidebarIcon(for: destination)") == 2
    assert "Image(systemName: destination.symbolName)" in mac
    assert "case .capture: .captureHat" in mac
    assert "case .recordings: .recordingsHat" in mac
    assert "case .settings: nil" in mac

    transcript_view = content_view[
        content_view.index("var transcript: some View") : content_view.index(
            "func decisionCard"
        )
    ]
    assert "ScrollViewReader" in transcript_view
    assert "ScrollView" in transcript_view
    assert '.id("scarecrow.mac.liveTranscript.bottom")' in transcript_view
    assert ".onChange(of: model.transcriptAppendRevision)" in transcript_view
    assert (
        'proxy.scrollTo("scarecrow.mac.liveTranscript.bottom", anchor: .bottom)'
        in transcript_view
    )
    assert transcript_view.count("maxHeight: .infinity") >= 2

    utility_strip = content_view[
        content_view.index("var captureUtilityStrip") : content_view.index(
            "var transcript: some View"
        )
    ]
    assert utility_strip.count("levelGauge(") == 2
    # The meters are icon-led; the word survives as the accessibility label.
    assert '"Mic", symbol: "mic.fill"' in utility_strip
    assert '"System", symbol: "speaker.wave.2.fill"' in utility_strip
    # The growth range is the contract; the stacked metrics also carry an
    # explicit leading alignment.
    assert ".frame(minWidth: 80, idealWidth: 120, maxWidth: 160" in utility_strip
    assert "HStack(spacing: ScarecrowDesign.Spacing.s)" in utility_strip
    assert "ScarecrowDesign.Metrics.minimumHitTarget" in utility_strip
    assert "minHeight: 42" not in utility_strip
    assert "ProgressView" not in utility_strip
    for annotation in ("context", "task", "speakers", "notes"):
        assert f"case {annotation}" in mac
        assert '"annotation-\\(category.rawValue)"' in utility_strip
    level_gauge = content_view[
        content_view.index("func levelGauge") : content_view.index(
            "func annotationEditor"
        )
    ]
    # 2026-09-18: the 10pt vertical sliver read as a rendering artifact at Mac
    # sizes, and the continuous bar that replaced it vanished at idle. The meter
    # is a segmented ladder whose unlit segments stay visible with no signal.
    assert (
        "ScarecrowMacLevelMeter(level: muted ? 0 : value, isMuted: muted)"
        in level_gauge
    )
    assert "private static let segmentCount = 12" in level_gauge
    assert ".frame(height: Self.segmentHeight)" in level_gauge
    assert ".frame(maxWidth: .infinity)" in level_gauge
    assert "Color.scarecrowTextMuted.opacity(0.22)" in level_gauge
    # The ladder must render outside the native Menu label, which drops the
    # composite label's meter on macOS. The transparent target still covers it.
    assert level_gauge.index("ScarecrowMacLevelMeter(level:") < level_gauge.index(
        "Menu {"
    )
    assert "Color.clear" in level_gauge
    assert ".allowsHitTesting(false)" in level_gauge
    assert '.accessibilityLabel("\\(label) gain")' in level_gauge
    assert ".accessibilityValue(" in level_gauge

    editor = content_view[
        content_view.index("func annotationEditor") : content_view.index(
            "private func formatElapsed"
        )
    ]
    for required in (
        'Button("Close")',
        'Button("Delete", role: .destructive)',
        '"Flag This Moment" : "Save"',
        "TextEditor",
    ):
        assert required in editor
    for command in (
        "model.createAnnotation(category, text: text)",
        "model.updateAnnotation(target, text: text)",
        "model.deleteAnnotation(annotation)",
    ):
        assert command in editor

    # Owner Start test 2026-10-09: Enter saves, save closes the pane, Name is
    # single-valued (no New), the name shows in the Capture header, and the
    # empty app picker is replaced by an honest notice.
    assert ".onSubmit {" in editor
    # Participants are single-valued too (2026-10-12): Save edits the session's list.
    assert "if selected != nil, category != .name, category != .speakers {" in editor
    assert editor.count("annotationPane.close()") >= 2
    native = ROOT / "native/ScarecrowMac"
    layout = (native / "Views/ScarecrowMacContentView+Layout.swift").read_text()
    assert "Text(model.effectiveSessionName)" in layout
    assert '"scarecrow.capture.name"' in layout
    audio = (native / "Views/ScarecrowMacContentView+AudioControls.swift").read_text()
    assert "notice(status.text" in audio
    assert 'id: "scarecrow.audio.routing.status"' in audio
    for selector in (
        "model.selectRoutingMode",
        "model.selectedCaptureApps",
        "model.selectCaptureApp",
        "ForEach(model.captureApps)",
        "model.isAppInventoryAvailable",
    ):
        assert selector in audio
    for removed_selector in (
        "Remembered app routing",
        'id: "mode.include"',
        'id: "mode.exclude"',
        'id: "app.\\(app.bundleID)"',
    ):
        assert removed_selector not in audio
    transcript_vm = (
        native / "ViewModels/ScarecrowLocalRecorderViewModel+Transcript.swift"
    ).read_text()
    assert (
        "guard !isDuplicateSavedAnnotation(lane: lane, text: text) else { return }"
        in transcript_vm
    )

    # Participants are edited as rows (a name and a side each), so no note-syntax
    # example is shown or can be seeded into a draft and saved.
    speakers = mac[
        mac.index("public enum ScarecrowMacAnnotationCategory") : mac.index(
            "public struct ScarecrowMacAnnotationPaneState"
        )
    ]
    assert "formatHint" not in mac
    assert "mic:Dave" not in mac
    assert 'case .speakers: return "Name"' in speakers

    recovery = content_view[
        content_view.index("var recorderRecovery") : content_view.index(
            "func destinationContainer"
        )
    ]
    assert 'Button("Retry") { model.retryConnection() }' in recovery

    connection_source = (
        ROOT
        / "native"
        / "ScarecrowMac"
        / "ViewModels"
        / "ScarecrowLocalRecorderViewModel+Connection.swift"
    ).read_text()
    notices = (native / "Models/ScarecrowRecorderNotices.swift").read_text()
    connection_recovery = connection_source[
        connection_source.index("func apply(connection:") : connection_source.index(
            "\n    }\n", connection_source.index("func apply(connection:")
        )
    ]
    annotations = (
        native / "ViewModels/ScarecrowLocalRecorderViewModel+Annotations.swift"
    ).read_text()
    terminal_recovery = annotations[
        annotations.index("func applyRuntimeState") : annotations.index(
            "/// Replaces the local annotation list"
        )
    ]
    # The card uses the typed allowlist for copy, while diagnostics stay bounded.
    assert "diagnostic.errorKind.plainSentence" in notices
    assert "return .connectionDegraded(diagnostic)" in connection_source
    assert "failureKind(inPresentation:" not in connection_source
    assert "errorMessage = reason" not in connection_recovery
    assert (
        "ScarecrowLog.shared.warning("
        "ScarecrowLogCategory.bridge, diagnostic.presentation)" in connection_recovery
    )
    assert "setRecorderNotice(connectionDegradedNotice)" in terminal_recovery
    assert "errorMessage = reason" not in terminal_recovery

    summary = content_view[
        content_view.index("private var recordingsSettingsCard") : content_view.index(
            "private var accessCard"
        )
    ]
    for fact in (
        "summary.recordingCount",
        "summary.totalLocalBytes",
        "summary.unknownSizeCount",
        "summary.recordingsDirectory.path",
    ):
        assert fact in summary
    assert 'ProgressView("Loading local library…")' in summary
    assert 'return "\\(known) + \\(summary.unknownSizeCount) unknown"' in summary
    assert 'status = "No iPhone paired."' in mac
    assert "Paired iPhone" in mac
    assert '"Paired"' in mac
    assert "Last direct contact" in mac

    for source in (mac, ios):
        assert ".contextMenu {" in source
        assert 'Button("Share Audio"' in source

    from scarecrow.runtime_protocol import CommandName

    assert CommandName.NOTE.value == "note"
    native_runtime = module_text("scarecrow/native_runtime")
    assert "CommandName.NOTE" in native_runtime

    bridge_path = ROOT / "native" / "ScarecrowMac" / "ScarecrowBridgeClient.swift"
    bridge = bridge_path.read_text()
    python_bridge = module_text("scarecrow/native_bridge")
    assert "heartbeatInterval" in bridge
    assert "private func monitorConnection(" in bridge
    assert (
        "var nextHeartbeatAt = dependencies.now().addingTimeInterval(heartbeatInterval)"
        in bridge
    )
    assert "var lastInboundAt = dependencies.now()" in bridge
    assert (
        "let livenessDeadline = lastInboundAt.addingTimeInterval(heartbeatTimeout)"
        in bridge
    )
    assert ("let readDeadline = min(nextHeartbeatAt, livenessDeadline)") in bridge
    assert (
        "let readTimeout = max("
        "0.001, readDeadline.timeIntervalSince(dependencies.now()))" in bridge
    )
    assert "transport.readFrame(timeout: readTimeout)" in bridge
    assert "transport.readFrame(timeout: heartbeatInterval)" not in bridge
    assert "await Self.reap(child, sleep: dependencies.sleep)" in bridge
    assert "private static func reap(" in bridge
    assert "SIGKILL" in bridge
    assert "waitUntilExit()" not in bridge
    assert "DEFAULT_CLIENT_IDLE_TIMEOUT = 30.0" in python_bridge
    assert 'accessibilityIdentifier("scarecrow.recordings.catalog")' in mac
    assert 'accessibilityIdentifier("scarecrow.recordings.refresh")' in mac
    assert "onRecordingCommitted" in mac
    receiver_path = ROOT / "native" / "ScarecrowMac" / "ScarecrowNearbyReceiver.swift"
    assert "onCommitted()" in receiver_path.read_text()


def test_manual_prior_recording_browse_remains_in_context_pane() -> None:
    """Quiet passive discovery retains an explicit, secondary browse entry."""
    source = mac_source()
    assert 'accessibilityIdentifier("scarecrow.context.browseEarlier")' in source
    assert (
        "Task { await model.priorContextModel.seriesModel.browseEarlier() }" in source
    )
