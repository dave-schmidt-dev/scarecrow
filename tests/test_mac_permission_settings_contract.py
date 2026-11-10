import re
from pathlib import Path

from tests.mac_source import MAC_DIR, mac_source, mac_source_files
from tests.swift_source import assert_unique, mac_tests_source

ROOT = Path(__file__).resolve().parents[1]
MAC_TESTS_DIR = ROOT / "native" / "ScarecrowMacTests"
PERMISSION_SEAM = MAC_DIR / "Services" / "ScarecrowMicrophonePermission.swift"
COORDINATOR = MAC_DIR / "Services" / "ScarecrowMacCoordinator.swift"
SPEECH_STACK = MAC_DIR / "Services" / "ScarecrowSpeechStack.swift"
CORE_TYPES = MAC_DIR / "Models" / "ScarecrowMacCoreTypes.swift"
VIEW_MODEL = MAC_DIR / "ViewModels" / "ScarecrowMacViewModel.swift"
LEGACY_STT_TESTS = MAC_TESTS_DIR / "ScarecrowMacLegacySTTTests.swift"
MAC_TEST_DOUBLES = MAC_TESTS_DIR / "ScarecrowMacTestDoubles.swift"


def test_mac_settings_exposes_truthful_recording_permission_actions() -> None:
    source = mac_source()
    access_card = source[
        source.index("private var accessCard") : source.index(
            "private var retryRecorderButton"
        )
    ]

    assert "AVAudioApplication.shared.recordPermission" in source
    assert "AVAudioApplication.requestRecordPermission()" in source
    assert 'case .allowed: "Allowed"' in source
    assert 'case .notRequested: "Not requested"' in source
    assert 'case .denied: "Denied"' in source
    assert 'label: "Microphone: \\(model.microphonePermissionState.label)"' in source
    assert 'Button("Allow Microphone")' in source
    assert 'Button("Open Microphone Settings")' in source
    assert "ScarecrowMacSystemSettings.openMicrophonePrivacy()" in access_card
    assert 'ProgressView("Requesting microphone access…")' in source
    assert "model.microphonePermissionState == .notRequested" in access_card
    assert "model.microphonePermissionState == .denied" in access_card
    assert access_card.index("model.microphonePermissionState == .notRequested") < (
        access_card.index('Button("Allow Microphone")')
    )
    assert access_card.index("model.microphonePermissionState == .denied") < (
        access_card.index('Button("Open Microphone Settings")')
    )


def test_system_audio_guidance_never_claims_a_preflight_status() -> None:
    source = mac_source()

    assert (
        '"macOS requests System Audio Recording when the first tap-backed '
        'recording starts."' in source
    )
    assert 'label: "System Audio Recording"' in source
    # Microphone access deep-links to its own pane; only System Audio
    # Recording still opens the Settings app.
    assert source.count('Button("Open System Settings")') == 1
    assert "systemAudioPermissionState" not in source


def test_start_requests_microphone_before_bridge_start_command() -> None:
    source = mac_source()
    start = source.index("public func start()")
    permission_helper = source.index(
        "private func requestMicrophonePermission(\n        startPayload:", start
    )
    start_body = source[start:permission_helper]
    assert "let micSpeakerSnapshot = defaultMicSpeakers" in start_body
    assert "let meetingTypeSnapshot = nextMeetingType" in start_body
    assert "startPayload: payload" in start_body
    assert "defaultMicSpeakers: micSpeakerSnapshot" in start_body
    assert "meetingType: meetingTypeSnapshot" in start_body

    request_body = source[
        permission_helper : source.index("public func pause()", permission_helper)
    ]
    permission_request = request_body.index(
        "let granted = await microphonePermission.requestRecordingPermission()"
    )
    granted_guard = request_body.index("guard granted else {")
    payload_snapshot = request_body.index("var startCommandPayload = startPayload")
    defaults_encode = request_body.index('startCommandPayload["mic_speaker_defaults"]')
    command_start = re.search(
        r'command\(\s*"start"\s*,\s*payload:\s*startCommandPayload\b',
        request_body,
    )
    assert command_start is not None
    assert permission_request < granted_guard < payload_snapshot < defaults_encode
    assert defaults_encode < command_start.start()
    assert "ScarecrowRecordingDefaults.micSpeakerDefaultsForStart(" in request_body
    assert "defaultMicSpeakers: defaultMicSpeakers ?? []" in request_body
    assert "staged: stagedParticipants" in request_body
    assert "wasExplicitlyStaged: participantsWereExplicitlyStaged" in request_body
    assert re.search(
        r'startCommandPayload\["mic_speaker_defaults"\]\s*=\s*'
        r"String\(decoding:\s*encoded,\s*as:\s*UTF8\.self\)",
        request_body,
    )


def test_microphone_permission_types_are_preserved_in_the_services_seam() -> None:
    service = PERMISSION_SEAM.read_text(encoding="utf-8")

    assert (
        "public protocol ScarecrowMacMicrophonePermissionProviding: AnyObject"
        in service
    )
    assert "public enum ScarecrowMacMicrophonePermissionState: Equatable" in service
    assert "public final class LiveScarecrowMacMicrophonePermissionProvider" in service
    for behavior in (
        "AVAudioApplication.shared.recordPermission",
        "AVAudioApplication.requestRecordPermission()",
        'case .allowed: "Allowed"',
        'case .notRequested: "Not requested"',
        'case .denied: "Denied"',
    ):
        assert behavior in service
        assert behavior in mac_source()


def test_mac_source_orders_the_permission_seam_after_core_types() -> None:
    names = [path.relative_to(MAC_DIR).as_posix() for path in mac_source_files()]
    assert names.index("Services/ScarecrowMicrophonePermission.swift") == (
        names.index("Models/ScarecrowMacCoreTypes.swift") + 1
    )


def test_session_id_validator_is_preserved_in_core_types() -> None:
    core_types = CORE_TYPES.read_text(encoding="utf-8")
    assert "public enum ScarecrowMacSessionIDValidator" in core_types
    assert "public static func isValidSessionID(_ value: String) -> Bool" in core_types
    assert "public static func isValid(" not in core_types
    loader = (MAC_DIR / "Services" / "ScarecrowMacArtifactLoader.swift").read_text(
        encoding="utf-8"
    )
    assert "ScarecrowMacSessionIDValidator.isValidSessionID(sessionID)" in loader


def test_legacy_stt_and_cloud_components_are_retired() -> None:
    assert not COORDINATOR.exists()
    assert not SPEECH_STACK.exists()
    assert not VIEW_MODEL.exists()
    assert not LEGACY_STT_TESTS.exists()
    app = mac_source()
    assert "ScarecrowMacViewModel" not in app
    assert "ScarecrowMacCoordinator" not in app
    assert "ScarecrowSpeechStack" not in app
    remaining = mac_tests_source()
    # The free temporaryDirectory(for:) helper moved to the shared doubles
    # file; it must occur exactly once across the whole Mac test family, and
    # every descendant of the original host file is still scanned, so a
    # retired case cannot reappear in one of the splits.
    assert_unique(remaining, "func temporaryDirectory(for testCase: XCTestCase)")
    assert "func temporaryDirectory(for testCase: XCTestCase)" in (
        MAC_TEST_DOUBLES.read_text(encoding="utf-8")
    )
    for case in (
        "testExactManifestThenChunkFetchAndTranscript",
        "testAssetsAreCopiedBeforeRead",
        "testSizeDigestWAVAndVADFailures",
        "testBusyTimeoutAndAccountErrors",
        "testSpeechStackEndpointPrefersRuntimeOverrideAndRejectsBlankValues",
        "testSpeechDaemonProtocolMatchesVersionTwoFraming",
    ):
        assert case not in remaining
