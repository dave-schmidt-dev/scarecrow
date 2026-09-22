"""Static guard for the Phase 1 construction migration."""

from __future__ import annotations

from pathlib import Path


def test_capture_modules_route_construction_through_factories() -> None:
    app = Path("scarecrow/app.py").read_text(encoding="utf-8")
    capture = Path("scarecrow/capture.py").read_text(encoding="utf-8")
    executor = Path("scarecrow/capture_executor.py").read_text(encoding="utf-8")
    devices = Path("scarecrow/devices.py").read_text(encoding="utf-8")

    assert "self._runtime_capture = CaptureExecutor(" in app
    assert "app._factories.session_factory(" in capture
    assert "app._factories.recorder_factory(" in capture
    assert "app._factories.system_capture_factory(" in capture
    assert "app._factories.aec_factory(" in capture
    assert "factories.recorder_factory" in capture
    assert "factories.system_capture_factory" in capture
    assert "factories.recorder_factory" in devices
    assert "self._factories = factories or CaptureFactories.defaults()" in executor
    assert (
        "self._recorder_factory = recorder_factory or self._factories.recorder_factory"
        in executor
    )


def test_native_owner_accepts_the_typed_bundle() -> None:
    executor = Path("scarecrow/capture_executor.py").read_text(encoding="utf-8")
    assert "factories: CaptureFactories | None = None" in executor
    assert "self._factories = factories or CaptureFactories.defaults()" in executor


def test_tui_resource_projection_is_explicit_and_immutable() -> None:
    executor = Path("scarecrow/capture_executor.py").read_text(encoding="utf-8")
    assert "class CaptureResourceView" in executor
    assert "@dataclass(frozen=True, slots=True)" in executor
    assert "def resource_view" in executor
    assert "def update_resources" in executor
    assert "__getattribute__" not in executor
    assert "__setattr__" not in executor


def test_app_has_no_capture_resource_storage_slots() -> None:
    source = Path("scarecrow/app.py").read_text(encoding="utf-8")
    for name in (
        "_session",
        "_audio_recorder",
        "_sys_capture",
        "_aec_capture",
        "_far_sink_holder",
        "_mic_tap_handle",
    ):
        assert f"self.{name} =" not in source


def test_constructor_anchor_guard_fails_closed() -> None:
    """Concrete patch targets must not return as construction authority."""

    paths = [
        Path("scarecrow/app.py"),
        Path("scarecrow/capture.py"),
        Path("scarecrow/devices.py"),
        Path("scarecrow/native_runtime.py"),
        Path("scarecrow/sys_audio.py"),
        Path("scarecrow/audio_tap.py"),
        Path("tests/conftest.py"),
        Path("tests/functional_harness.py"),
        Path("tests/test_startup.py"),
        Path("tests/test_aec_far_tee.py"),
        Path("tests/test_app.py"),
        Path("tests/test_app_aec_routing.py"),
        Path("tests/test_app_context_menu.py"),
        Path("tests/test_app_discard_teardown.py"),
        Path("tests/test_app_echo_ordering.py"),
        Path("tests/test_app_infobar.py"),
        Path("tests/test_app_interrupted_sessions.py"),
        Path("tests/test_app_mute_controls.py"),
        Path("tests/test_app_notes.py"),
        Path("tests/test_app_pending_batch_marker.py"),
        Path("tests/test_app_rebuild_generation.py"),
        Path("tests/test_app_recording.py"),
        Path("tests/test_app_segment_rotation.py"),
        Path("tests/test_app_shutdown.py"),
        Path("tests/test_app_sys_audio.py"),
        Path("tests/test_app_sys_vad.py"),
        Path("tests/test_app_vad_events.py"),
        Path("tests/test_capture.py"),
        Path("tests/test_devices.py"),
        # Exclude this guard's own forbidden-target literals.
    ]
    forbidden = (
        "scarecrow.app.Session",
        "scarecrow.app.AudioRecorder",
        "scarecrow.sys_audio.SystemAudioCapture",
        "scarecrow.capture.AudioRecorder",
        "scarecrow.devices.AudioRecorder",
        "scarecrow.app.EchoCancelledCapture",
        "scarecrow.audio_tap.create_mic_tap_aggregate",
    )
    violations = [
        f"{path}: {needle}"
        for path in paths
        for needle in forbidden
        if needle in path.read_text(encoding="utf-8")
    ]
    assert not violations, "legacy constructor patch targets remain: " + "; ".join(
        violations
    )
