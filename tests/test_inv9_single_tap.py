"""Mechanical INV-9 and archive-format gates.

AST guards prohibit independent capture paths. Actual native owner tests
exercise aggregate allocation and input opens through synthetic hardware,
including admitted switch and topology replacement; no device is accessed.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf

from scarecrow.session import Session, resolve_audio_path
from tests import native_pipeline_harness as native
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
    mixins = {
        "SystemAudioIngestionMixin": (
            "system_audio_ingestion.py",
            "scarecrow.system_audio_ingestion",
            {"ingest_frames"},
        ),
        "SystemAudioTerminalMixin": (
            "system_audio_terminal.py",
            "scarecrow.system_audio_terminal",
            {"start", "stop"},
        ),
        "SystemAudioWriterMixin": (
            "system_audio_writer.py",
            "scarecrow.system_audio_writer",
            {"_writer_loop"},
        ),
    }
    mixin_trees = {
        name: _tree(PRODUCTION_ROOT / spec[0]) for name, spec in mixins.items()
    }
    capture = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SystemAudioCapture"
    )
    for name, (filename, module, required_methods) in mixins.items():
        assert any(
            isinstance(base, ast.Name) and base.id == name for base in capture.bases
        )
        assert any(
            isinstance(node, ast.ImportFrom)
            and node.module == module
            and any(alias.name == name for alias in node.names)
            for node in tree.body
        )
        mixin = next(
            node
            for node in mixin_trees[name].body
            if isinstance(node, ast.ClassDef) and node.name == name
        )
        methods = {
            node.name
            for node in mixin.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert required_methods <= methods, f"{filename} lost lifecycle methods"

    trees = [tree, *mixin_trees.values()]
    nodes = [node for source_tree in trees for node in ast.walk(source_tree)]
    imported_modules = {
        alias.name.split(".", 1)[0]
        for node in nodes
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "sounddevice" not in imported_modules
    assert not any(
        isinstance(node, ast.ImportFrom)
        and (
            node.module == "sounddevice"
            or any(alias.name == "InputStream" for alias in node.names)
        )
        for node in nodes
    )
    assert not any(
        isinstance(node, ast.Attribute) and node.attr == "InputStream" for node in nodes
    )
    assert not any(
        isinstance(node, ast.Name) and node.id == "InputStream" for node in nodes
    )
    forbidden_aggregate = {
        "create_mic_tap_aggregate",
        "destroy_mic_tap_aggregate",
        "AudioHardwareCreateProcessTap",
        "AudioHardwareDestroyProcessTap",
        "create_aggregate_device",
        "destroy_aggregate_device",
    }
    assert not any(
        (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in forbidden_aggregate
        )
        or (isinstance(node, ast.Call) and _name(node.func) in forbidden_aggregate)
        or (
            isinstance(node, (ast.Import, ast.ImportFrom))
            and any(
                alias.name.rsplit(".", 1)[-1] in forbidden_aggregate
                for alias in node.names
            )
        )
        for node in nodes
    )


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

    native_tree = _tree(PRODUCTION_ROOT / "capture_executor" / "startup.py")
    native_start = next(
        node
        for node in ast.walk(native_tree)
        if isinstance(node, ast.FunctionDef) and node.name == "start"
    )
    calls = [node for node in ast.walk(native_start) if isinstance(node, ast.Call)]
    prepared = [node for node in calls if _name(node.func) == "_prepare_tap"]
    inputs = [node for node in calls if _name(node.func) == "_start_controlled_source"]
    assert len(prepared) == 1 and inputs
    assert prepared[0].lineno < min(node.lineno for node in inputs)
    assert not any(_name(node.func) == "create_mic_tap_aggregate" for node in calls)


async def test_native_aggregate_precedes_inputs_and_remains_single_across_swaps(
    monkeypatch,
) -> None:
    """Count actual native allocations/opens, not a second capture-plane fake."""
    from scarecrow import devices
    from scarecrow.aec_capture import capture as aec_module
    from scarecrow.audio_tap import MicTapHandle

    live, allocations, opened = set(), [], []
    replaced = native.replace
    constructor = native.SyntheticInputStream.__init__

    def allocated(value, **kwargs):
        result = replaced(value, **kwargs)
        if isinstance(result, MicTapHandle):
            assert not live, (
                "a second aggregate was allocated before retiring the first"
            )
            live.add(result.aggregate_id)
            allocations.append(result)
        return result

    def input_opened(stream, **kwargs):
        assert len(live) == 1, "input opened before aggregate allocation"
        opened.append((stream, next(iter(live))))
        return constructor(stream, **kwargs)

    monkeypatch.setattr(native, "replace", allocated)
    monkeypatch.setattr(native.SyntheticInputStream, "__init__", input_opened)
    async with native.native_pipeline(sys_audio=True, with_runtime=True) as owner:

        def destroyed(handle):
            assert handle.aggregate_id in live
            live.remove(handle.aggregate_id)

        aec_module.destroy_mic_tap_aggregate.side_effect = destroyed
        assert len(allocations) == 1 and len(opened) == 2
        assert owner.aec_capture._handle is allocations[0]
        assert owner.sys_capture is not None
        assert (
            inspect.unwrap(owner._far_sink_holder.target).__self__ is owner.sys_capture
        )
        old, raw, system = owner.aec_capture, owner.audio_recorder, owner.sys_capture
        owner.switch_input(0)
        assert old._terminal_outcome.ok and old._handle is None
        assert owner.aec_capture._handle is allocations[1]
        assert len(live) == 1 and len(allocations) == 2 and len(opened) == 4
        assert owner.audio_recorder is not raw and owner.sys_capture is system

        old, raw, system = owner.aec_capture, owner.audio_recorder, owner.sys_capture
        owner._ca_baseline_session = owner.session
        owner._ca_device_count, owner._ca_device_uids = 4, None
        topology = devices.DeviceTopology(count=3, uids=frozenset({"external"}))
        with patch("scarecrow.devices.snapshot_device_topology", return_value=topology):
            assert owner.sync_audio_devices_if_stale()
            native._bounded_wait(
                lambda: owner._runtime.lifecycle.active is None, "INV9 topology refresh"
            )
        assert old._terminal_outcome.ok and old._handle is None
        assert system.terminal_outcome.ok and system.is_durably_closed
        assert owner.aec_capture._handle is allocations[2]
        assert owner.audio_recorder is not raw and owner.sys_capture is not system
        assert len(live) == 1 and len(allocations) == 3 and len(opened) == 6
        assert (
            inspect.unwrap(owner._far_sink_holder.target).__self__ is owner.sys_capture
        )
    assert not live and all(stream.closed for stream, _ in opened)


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
