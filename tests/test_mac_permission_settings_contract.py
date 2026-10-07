import re
from pathlib import Path

from tests.mac_source import MAC_DIR, mac_source, mac_source_files

ROOT = Path(__file__).resolve().parents[1]
MAC_TESTS_DIR = ROOT / "native" / "ScarecrowMacTests"
PERMISSION_SEAM = MAC_DIR / "Services" / "ScarecrowMicrophonePermission.swift"
VIEW_MODEL = MAC_DIR / "ViewModels" / "ScarecrowMacViewModel.swift"
LEGACY_STT_TESTS = MAC_TESTS_DIR / "ScarecrowMacLegacySTTTests.swift"
LEGACY_STT_HOST = MAC_TESTS_DIR / "ScarecrowMacTests.swift"

LEGACY_STT_CASES = (
    "testExactManifestThenChunkFetchAndTranscript",
    "testAssetsAreCopiedBeforeRead",
    "testSizeDigestWAVAndVADFailures",
    "testBusyTimeoutAndAccountErrors",
    "testSessionIDValidation",
    "testSpeechStackEndpointPrefersRuntimeOverrideAndRejectsBlankValues",
    "testSpeechDaemonProtocolMatchesVersionTwoFraming",
)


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
    assert 'Button("Open System Settings")' in source
    assert 'ProgressView("Requesting microphone access…")' in source
    assert "model.microphonePermissionState == .notRequested" in access_card
    assert "model.microphonePermissionState == .denied" in access_card
    assert access_card.index("model.microphonePermissionState == .notRequested") < (
        access_card.index('Button("Allow Microphone")')
    )
    assert access_card.index("model.microphonePermissionState == .denied") < (
        access_card.index('Button("Open System Settings")')
    )


def test_system_audio_guidance_never_claims_a_preflight_status() -> None:
    source = mac_source()

    assert (
        '"macOS requests System Audio Recording when the first tap-backed '
        'recording starts."' in source
    )
    assert 'label: "System Audio Recording"' in source
    assert source.count('Button("Open System Settings")') == 2
    assert "systemAudioPermissionState" not in source


def test_start_requests_microphone_before_bridge_start_command() -> None:
    source = mac_source()
    start = source.index("public func start()")
    request = source.index("requestMicrophonePermission(startPayload: payload)", start)
    request_body = source[request : source.index("public func pause()", request)]
    assert re.search(
        r'command\(\s*"start"\s*,\s*payload:\s*startPayload\b', request_body
    )


def test_microphone_permission_types_are_preserved_in_the_services_seam() -> None:
    service = PERMISSION_SEAM.read_text(encoding="utf-8")
    view_model = VIEW_MODEL.read_text(encoding="utf-8")

    assert (
        "public protocol ScarecrowMacMicrophonePermissionProviding: AnyObject"
        in service
    )
    assert "public enum ScarecrowMacMicrophonePermissionState: Equatable" in service
    assert "public final class LiveScarecrowMacMicrophonePermissionProvider" in service
    for declaration in (
        "ScarecrowMacMicrophonePermissionProviding",
        "ScarecrowMacMicrophonePermissionState",
        "LiveScarecrowMacMicrophonePermissionProvider",
    ):
        assert declaration not in view_model
    for behavior in (
        "AVAudioApplication.shared.recordPermission",
        "AVAudioApplication.requestRecordPermission()",
        'case .allowed: "Allowed"',
        'case .notRequested: "Not requested"',
        'case .denied: "Denied"',
    ):
        assert behavior in service
        assert behavior in mac_source()


def test_mac_source_orders_the_permission_seam_after_the_view_model() -> None:
    names = [path.relative_to(MAC_DIR).as_posix() for path in mac_source_files()]
    assert names.index("Services/ScarecrowMicrophonePermission.swift") == (
        names.index("ViewModels/ScarecrowMacViewModel.swift") + 1
    )


def test_legacy_stt_cases_and_helpers_are_extracted_into_the_named_seam() -> None:
    legacy = LEGACY_STT_TESTS.read_text(encoding="utf-8")
    remaining = LEGACY_STT_HOST.read_text(encoding="utf-8")

    for case in LEGACY_STT_CASES:
        assert f"func {case}(" in legacy
        assert case not in remaining
    for helper in ("class FakeDatabase", "class FakeSpeech", "struct Fixture"):
        assert helper in legacy
        assert helper not in remaining
    assert "func temporaryDirectory(for testCase: XCTestCase)" in remaining
    assert "func temporaryDirectory" not in legacy


def test_legacy_stt_seam_uses_the_shared_temporary_directory_helper() -> None:
    legacy = LEGACY_STT_TESTS.read_text(encoding="utf-8")
    assert "try temporaryDirectory(for: testCase)" in legacy
    assert "String(repeating: self, count: count)" in legacy
    assert ".repeated(" not in LEGACY_STT_HOST.read_text(encoding="utf-8")
