from pathlib import Path

from tests.mac_source import mac_source
from tests.python_source import module_text

ROOT = Path(__file__).resolve().parents[1]


def test_mac_parity_surface_and_recovery_contract_is_present() -> None:
    app = mac_source()
    bridge = (ROOT / "native/ScarecrowMac/ScarecrowBridgeClient.swift").read_text(
        encoding="utf-8"
    )
    wire_types = (
        ROOT / "native/ScarecrowMac/Models/ScarecrowBridgeWireTypes.swift"
    ).read_text(encoding="utf-8")
    for command in (
        "input_devices",
        "switch_input",
        "mute",
        "gain",
        "flush",
        "stop_without_summary",
        "speaker_recall",
    ):
        assert f'"{command}"' in app
    for command in ("stop_without_summary", "speaker_recall"):
        assert f'"{command}"' in bridge or f'"{command}"' in wire_types
    for artifact in ("transcript.jsonl", "summary.md", "summary.html", "summary.pdf"):
        assert f'"{artifact}"' in app
    assert "unsupportedCapabilityMessage" in app
    assert "recoverProcessing" in app
    assert "typedPayload" in wire_types or "typedPayload" in bridge


def test_stop_finalization_and_native_timeout_preserve_bridge_heartbeat() -> None:
    python_bridge = module_text("scarecrow/native_bridge")
    mac_bridge = (ROOT / "native/ScarecrowMac/ScarecrowBridgeClient.swift").read_text(
        encoding="utf-8"
    )
    assert "target=self._finalize_stop" in python_bridge
    assert "daemon=True" in python_bridge
    assert "if response.ok and queued:" in python_bridge
    assert 'case "stop", "stop_without_summary":' in mac_bridge
    assert "durableCloseResponseTimeout" in mac_bridge


def test_processing_controls_are_persistent_across_processing_and_review_ui() -> None:
    app = mac_source()
    protocol = (ROOT / "scarecrow/runtime_protocol.py").read_text(encoding="utf-8")
    pipeline = (ROOT / "scarecrow/pipeline.py").read_text(encoding="utf-8")
    for command in ("skip_processing", "discard_processing"):
        assert f'"{command}"' in app
        assert f'"{command}"' in protocol
    assert 'accessibilityIdentifier("skip-processing")' in app
    assert 'accessibilityIdentifier("discard-processing")' in app
    assert "model.runtimeState == .processing" in app
    assert "PROCESSING_CONTROL_FILENAME" in protocol
    assert "check_processing_control()" in pipeline


def test_canonical_runner_registers_both_new_python_files() -> None:
    runner = (ROOT / "scripts/run_test_suite.sh").read_text(encoding="utf-8")
    assert "tests/test_mac_tui_parity_contract.py" in runner
    assert "tests/test_mac_tui_parity_receipt.py" in runner


def test_receipt_checker_binds_the_candidate_executable_bytes() -> None:
    checker = (ROOT / "scripts/check_mac_tui_parity_receipt.py").read_text(
        encoding="utf-8"
    )
    assert '"candidate_executable_path"' in checker
    assert '"candidate_executable_sha256"' in checker
    assert "resolve(strict=True)" in checker
    assert "executable_sha256(canonical)" in checker
