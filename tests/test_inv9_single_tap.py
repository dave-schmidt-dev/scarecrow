"""Mechanical INV-9 and archive-format gates.

These tests deliberately inspect production syntax instead of relying on a
mocked CoreAudio stack: the invariant is about forbidden ownership paths and
the startup topology, not about whether a fake device happened to start.
"""

from __future__ import annotations

import ast
from pathlib import Path

import numpy as np
import soundfile as sf

from scarecrow.session import Session, resolve_audio_path
from tests.python_source import module_tree

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PRODUCTION_ROOT = PROJECT_ROOT / "scarecrow"

FORBIDDEN_TAP_SYMBOLS = {
    "create_system_tap",
    "destroy_system_tap",
    "rebuild_system_tap",
    "revalidate_tap_index",
    "list_audio_processes",
    "AudioProcess",
    "TapHandle",
}


def _name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_no_standalone_tap_symbols_remain_in_production_ast() -> None:
    """No deleted tap/recovery API may return through a production call site."""
    findings: list[str] = []
    for path in sorted(PRODUCTION_ROOT.rglob("*.py")):
        tree = _tree(path)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in FORBIDDEN_TAP_SYMBOLS:
                    findings.append(f"{path.name}:{node.lineno}:{node.name}")
            elif (
                isinstance(node, ast.Call) and _name(node.func) in FORBIDDEN_TAP_SYMBOLS
            ):
                findings.append(f"{path.name}:{node.lineno}:{_name(node.func)}()")
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                aliases = node.names
                for alias in aliases:
                    imported = alias.name.rsplit(".", 1)[-1]
                    if imported in FORBIDDEN_TAP_SYMBOLS:
                        findings.append(f"{path.name}:{node.lineno}:import {imported}")

    assert findings == [], "deleted standalone capture surface found: " + "; ".join(
        findings
    )


def test_system_audio_has_writer_only_lifecycle() -> None:
    """SystemAudioCapture cannot own a second PortAudio input stream."""
    tree = _tree(PRODUCTION_ROOT / "sys_audio.py")
    imported_modules = {
        alias.name.split(".", 1)[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "sounddevice" not in imported_modules
    assert not any(
        isinstance(node, ast.ImportFrom)
        and any(alias.name == "InputStream" for alias in node.names)
        for node in ast.walk(tree)
    )
    assert not any(
        isinstance(node, ast.Attribute) and node.attr == "InputStream"
        for node in ast.walk(tree)
    )
    assert not any(
        isinstance(node, ast.Name) and node.id == "InputStream"
        for node in ast.walk(tree)
    )
    methods = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert {"start", "stop", "ingest_frames"} <= methods


def test_startup_prebuilds_one_aggregate_and_recording_does_not_create_another() -> (
    None
):
    """Normal startup has one aggregate creation site, before recording."""
    main_tree = _tree(PRODUCTION_ROOT / "__main__.py")
    startup_calls = [
        node
        for node in ast.walk(main_tree)
        if isinstance(node, ast.Call) and _name(node.func) == "create_mic_tap_aggregate"
    ]
    assert len(startup_calls) == 1

    app_tree = module_tree("scarecrow/app")
    start_methods = [
        node
        for node in ast.walk(app_tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_start_recording"
    ]
    assert len(start_methods) == 1, "expected exactly one _start_recording method"
    start_method = start_methods[0]
    assert not any(
        isinstance(node, ast.Call) and _name(node.func) == "create_mic_tap_aggregate"
        for node in ast.walk(start_method)
    )


def test_legacy_stereo_and_aggregate_mono_archives_remain_consumable(
    tmp_path: Path, monkeypatch
) -> None:
    """Resolver, compression, playback, and diarizer downmix accept both formats."""
    session = Session(base_dir=tmp_path)
    legacy = session.audio_sys_path
    current = session.audio_sys_path_for_segment(2)
    sf.write(legacy, np.zeros((480, 2), dtype=np.float32), 48_000)
    sf.write(current, np.zeros(480, dtype=np.float32), 48_000)

    legacy_flac = session.compress_sys_audio()
    current_flac = session.compress_sys_audio_segment(2)
    assert legacy_flac is not None
    assert current_flac is not None
    assert resolve_audio_path(session.session_dir, "sys", 1) == legacy_flac
    assert resolve_audio_path(session.session_dir, "sys", 2) == current_flac
    assert sf.info(legacy_flac).channels == 2
    assert sf.info(current_flac).channels == 1

    from scarecrow import speaker_bootstrap
    from scarecrow.diarizer import _prepare_mono_audio

    class _CompletedProcess:
        def poll(self) -> int:
            return 0

        def wait(self) -> None:
            return None

    monkeypatch.setattr(speaker_bootstrap.playback.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        speaker_bootstrap.playback.subprocess,
        "Popen",
        lambda *_args, **_kwargs: _CompletedProcess(),
    )
    speaker_bootstrap._default_play_fn(legacy_flac, 0.0, 0.01)
    speaker_bootstrap._default_play_fn(current_flac, 0.0, 0.01)

    mono_dir = tmp_path / "mono"
    mono_dir.mkdir()
    downmixed = _prepare_mono_audio(legacy_flac, mono_dir)
    assert sf.info(downmixed).channels == 1
    assert _prepare_mono_audio(current_flac, mono_dir) == current_flac
    session.finalize()


def test_routing_bindings_have_no_audio_resource_construction_or_destruction():
    """The new property adapter can only borrow an existing owner handle."""
    forbidden = {
        "AudioHardwareCreateProcessTap",
        "AudioHardwareDestroyProcessTap",
        "create_mic_tap_aggregate",
        "destroy_mic_tap_aggregate",
        "create_aggregate_device",
        "destroy_aggregate_device",
        "InputStream",
        "ThreadPoolExecutor",
        "CaptureLifecycle",
        "RuntimeCoordinator",
    }
    for relative in ("tap_routing.py", "tap_routing_binding.py"):
        tree = _tree(PRODUCTION_ROOT / relative)
        calls = {
            _name(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)
        }
        assert calls.isdisjoint(forbidden), calls & forbidden
