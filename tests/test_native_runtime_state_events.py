"""State-event collection, response sequencing, and audited state writes."""

from __future__ import annotations

import ast
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    RuntimeState,
)
from scarecrow.native_runtime.recording_repair_scheduler import (
    RecordingRepairScheduler,
)


def test_recover_postprocessing_emits_state_after_releasing_runtime_lock(
    tmp_path: Path,
) -> None:
    class RecoveringCapture:
        session = None
        recovery_warning = None

        def recover_postprocessing(self, _session_name=None):
            self.session = SimpleNamespace(session_dir=tmp_path / "recovered")
            return "resumable"

        def stop(self):
            pass

    runtime: RuntimeCoordinator
    lock_states: list[bool] = []

    def sink(event):
        if event.name is EventName.STATE:
            lock_states.append(runtime._lock._is_owned())

    runtime = RuntimeCoordinator(capture=RecoveringCapture(), event_sink=sink)
    try:
        assert runtime.recover_postprocessing()
        assert lock_states == [False]
        events = runtime.drain_events()
        assert [event.name for event in events] == [EventName.STATE]
        assert events[0].payload["state"] == RuntimeState.PROCESSING.value
    finally:
        runtime.shutdown()


def test_legacy_reprocess_rollback_emits_restored_state(tmp_path: Path) -> None:
    class LegacyCapture:
        def prepare_legacy_reprocessing(self, *_args):
            pass

        def begin_postprocessing(self, _callback):
            return False

        def rollback_legacy_reprocessing_start(self):
            return True

        def stop(self):
            pass

    runtime = RuntimeCoordinator(capture=LegacyCapture(), recordings_root=tmp_path)
    try:
        with pytest.raises(RuntimeError, match="worker did not start"):
            runtime.reprocess_legacy("legacy", "0" * 64)
        states = [
            event.payload["state"]
            for event in runtime.drain_events()
            if event.name is EventName.STATE
        ]
        assert states == [RuntimeState.PROCESSING.value, RuntimeState.IDLE.value]
    finally:
        runtime.shutdown()


def test_repair_admission_keeps_its_processing_marker_silent(tmp_path: Path) -> None:
    class RecoveringCapture:
        session = None
        post_processing_pending = True
        postprocessing_resumable = True
        recovery_warning = None
        _pipeline_thread = None
        _recording = False

        def recover_postprocessing(self, _session_name=None):
            self.session = SimpleNamespace(session_dir=tmp_path / "repair")
            return "resumable"

        def begin_postprocessing(self, _callback):
            return True

        def stop(self):
            pass

    runtime = RuntimeCoordinator(capture=RecoveringCapture(), recordings_root=tmp_path)
    scheduler = RecordingRepairScheduler(runtime, tmp_path)
    try:
        assert scheduler._admit_postprocessing("repair") == "started"
        assert runtime.state is RuntimeState.PROCESSING
        assert not any(
            event.name is EventName.STATE for event in runtime.drain_events()
        )
    finally:
        runtime.shutdown()


def test_response_uses_one_atomic_state_and_event_sequence_read(
    tmp_path: Path, monkeypatch
) -> None:
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    snapshot = (RuntimeState.PAUSED, 42)
    calls = 0

    def read_snapshot():
        nonlocal calls
        calls += 1
        return snapshot

    monkeypatch.setattr(runtime, "_state_with_sequence", read_snapshot)
    try:
        response = runtime.dispatch({"command": "status", "request_id": "atomic"})
        assert response.state is RuntimeState.PAUSED
        assert response.state_sequence == 42
        assert calls >= 1
    finally:
        runtime.shutdown()


def test_response_paths_include_state_sequence(tmp_path: Path) -> None:
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        operation = runtime.dispatch_operation({"command": "status"})
        core_response = operation.wait(timeout=2).result
        control_response = runtime.dispatch({"command": "capture_snapshot"})
        router_response = runtime.dispatch({"command": "status"})
        for response in (core_response, control_response, router_response):
            assert response.state_sequence is not None
            assert response.to_message()["state_sequence"] == response.state_sequence
    finally:
        runtime.shutdown()


def test_interleaved_state_events_keep_sequences_in_collection_order(
    tmp_path: Path,
) -> None:
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    barrier = threading.Barrier(3)

    def transition(state: RuntimeState) -> None:
        barrier.wait()
        runtime._transition(state)

    first = threading.Thread(target=transition, args=(RuntimeState.RECORDING,))
    second = threading.Thread(target=transition, args=(RuntimeState.PAUSED,))
    try:
        first.start()
        second.start()
        barrier.wait()
        first.join(timeout=2)
        second.join(timeout=2)
        events = [
            event for event in runtime.drain_events() if event.name is EventName.STATE
        ]
        assert len(events) == 2
        assert [event.sequence for event in events] == sorted(
            event.sequence for event in events
        )
        assert [event.payload["state"] for event in events] in (
            [RuntimeState.RECORDING.value, RuntimeState.PAUSED.value],
            [RuntimeState.PAUSED.value, RuntimeState.RECORDING.value],
        )
    finally:
        runtime.shutdown()


def test_direct_state_assignments_are_audited() -> None:
    source_root = Path(__file__).parents[1] / "scarecrow" / "native_runtime"
    allowed = {
        ("core.py", "RuntimeCoordinator.__init__"): (
            "initialize the sole runtime state"
        ),
        ("events_state.py", "EventsStateMixin._transition_locked"): (
            "central state writer; collection and sequence assignment share the lock"
        ),
        (
            "recording_repair_scheduler.py",
            "RecordingRepairScheduler._admit_postprocessing",
        ): (
            "silent internal marker guard; a Swift processing-to-idle event would "
            "reset the owner's drafts"
        ),
        (
            "recording_repair_scheduler.py",
            "RecordingRepairScheduler._restore_admission_state",
        ): (
            "silent internal marker rollback; publishing idle would reset the "
            "owner's drafts"
        ),
    }
    found: set[tuple[str, str]] = set()

    for path in source_root.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

        def visit(
            node: ast.AST, parents: tuple[str, ...] = (), *, file_name: str = path.name
        ) -> None:
            if isinstance(node, ast.ClassDef):
                parents = (*parents, node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                parents = (*parents, node.name)
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
            else:
                targets = []
            if any(
                isinstance(target, ast.Attribute)
                and target.attr == "_state"
                and isinstance(target.value, ast.Name)
                and target.value.id in {"self", "runtime"}
                for target in targets
            ):
                owner = ".".join(parents[-2:])
                found.add((file_name, owner))
            for child in ast.iter_child_nodes(node):
                visit(child, parents, file_name=file_name)

        visit(tree)

    assert found <= set(allowed)
    assert all(allowed[key] for key in found)
    assert (
        "recording_repair_scheduler.py",
        "RecordingRepairScheduler._admit_postprocessing",
    ) in found
    assert (
        "recording_repair_scheduler.py",
        "RecordingRepairScheduler._restore_admission_state",
    ) in found
