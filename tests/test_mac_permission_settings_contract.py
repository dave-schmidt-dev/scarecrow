import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAC_SOURCE = ROOT / "native" / "ScarecrowMac" / "ScarecrowMac.swift"


def test_mac_settings_exposes_truthful_recording_permission_actions() -> None:
    source = MAC_SOURCE.read_text()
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
    source = MAC_SOURCE.read_text()

    assert (
        '"macOS requests System Audio Recording when the first tap-backed '
        'recording starts."' in source
    )
    assert 'label: "System Audio Recording"' in source
    assert source.count('Button("Open System Settings")') == 2
    assert "systemAudioPermissionState" not in source


def test_start_requests_microphone_before_bridge_start_command() -> None:
    source = MAC_SOURCE.read_text()
    start = source.index("public func start()")
    request = source.index("requestMicrophonePermission(startPayload: payload)", start)
    request_body = source[request : source.index("public func pause()", request)]
    assert re.search(
        r'command\(\s*"start"\s*,\s*payload:\s*startPayload\b', request_body
    )
