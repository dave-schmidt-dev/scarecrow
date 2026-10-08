"""Static native construction authority guards with rejected negative controls."""

from __future__ import annotations

import ast

import pytest

from tests.python_source import function_sources, module_text

_RESOURCE_FIELDS = {
    "_session",
    "_audio_recorder",
    "_sys_capture",
    "_aec_capture",
    "_far_sink_holder",
    "_mic_tap_handle",
}
_CONSTRUCTORS = {
    "Session",
    "AudioRecorder",
    "SystemAudioCapture",
    "EchoCancelledCapture",
    "create_mic_tap_aggregate",
}


def _direct_constructors(source):
    tree = ast.parse(source)
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _CONSTRUCTORS
    ]


def _resource_assignments(source):
    return [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute)
        and isinstance(node.ctx, ast.Store)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
        and node.attr in _RESOURCE_FIELDS
    ]


def test_capture_modules_route_construction_through_factories() -> None:
    source = module_text("scarecrow/capture_executor")
    assert not _direct_constructors(source)
    for name in (
        "_session_factory",
        "_recorder_factory",
        "_sys_capture_factory",
        "_aec_factory",
        "_aggregate_factory",
    ):
        tree = ast.parse(source)
        assert any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == name
            for node in ast.walk(tree)
        ), name
    assert "self._factories.batch_factory(" in source
    assert "self._factories.destroy_aggregate_factory(" in source
    assert _direct_constructors(source + "\nAudioRecorder()\n")


def test_native_owner_accepts_the_typed_bundle() -> None:
    source = module_text("scarecrow/capture_executor")
    assert "factories: CaptureFactories | None = None" in source
    assert "self._factories = factories or CaptureFactories.defaults()" in source
    for role in (
        "session",
        "recorder",
        "system_capture",
        "aec",
        "aggregate",
        "device_provider",
    ):
        attribute = f"{role}_factory" if role != "device_provider" else role
        assert f"self._factories.{attribute}" in source
    assert "batch = self._factories.batch_factory(" in source


def test_tui_resource_projection_is_explicit_and_immutable() -> None:
    """Native counterpart retains the immutable projection used by adapters."""
    from dataclasses import FrozenInstanceError

    from scarecrow.capture_executor.primitives import CaptureResourceView

    view = CaptureResourceView()
    with pytest.raises(FrozenInstanceError):
        view.session = object()
    source = module_text("scarecrow/capture_executor")
    assert "def resource_view" in source and "def update_resources" in source
    assert "__getattribute__" not in source and "__setattr__" not in source
    assert "@dataclass(frozen=True, slots=True)" in source


def test_app_has_no_capture_resource_storage_slots() -> None:
    """Native coordinator admits operations; executor alone stores resources."""
    source = module_text("scarecrow/native_runtime")
    assert not _resource_assignments(source)
    assert _resource_assignments(source + "\nself._audio_recorder = object()\n")
    executor = module_text("scarecrow/capture_executor")
    assert {node.attr for node in _resource_assignments(executor)} >= _RESOURCE_FIELDS


def test_constructor_anchor_guard_fails_closed() -> None:
    """Native runtime and admitted producers cannot reclaim direct constructors."""
    for module in ("scarecrow/native_runtime", "scarecrow/capture_executor"):
        source = module_text(module)
        assert not _direct_constructors(source), module
        for constructor in _CONSTRUCTORS:
            assert _direct_constructors(source + f"\n{constructor}()\n")
    factories = module_text("scarecrow/capture_factories")
    assert _direct_constructors(factories)
    for method in (
        "_make_recorder",
        "_make_session",
        "_make_system_capture",
        "_make_aec",
    ):
        # These are actual production call sites, not a fabricated owner method set.
        assert function_sources("scarecrow/capture_executor", method), method
