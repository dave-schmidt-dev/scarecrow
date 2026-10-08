"""Native static admission scope plus actual offthread rotation exclusion."""

from __future__ import annotations

import ast
import threading
from unittest.mock import patch

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import CommandName, RuntimeCommand
from tests.native_pipeline_harness import SyntheticInputStream, native_pipeline
from tests.python_source import class_methods

EXPECTED_SCOPED_METHODS = {
    "poll",
    "_dispatch_validated",
    "dispatch_operation",
    "dispatch_capture_operation",
}


def _find_scoped_methods():
    methods = [
        *class_methods("scarecrow/capture_executor/rotation", "RotationMixin"),
        *class_methods("scarecrow/native_runtime/command_router", "CommandRouterMixin"),
        *class_methods("scarecrow/native_runtime/core", "RuntimeCoordinator"),
    ]
    return {
        method.name: method
        for method in methods
        if ("dispatch" in method.name or method.name == "poll")
        and any(
            isinstance(node, ast.Attribute)
            and node.attr
            in {"capture", "_call_capture", "_call_capture_with", "_stt_source"}
            for node in ast.walk(method)
        )
    }


def _has_poll_guard(method):
    """Production policy must exclude the branch containing the actual drain."""
    fenced = any(
        isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "vad_fenced"
            for target in node.targets
        )
        and "active is not None" in ast.unparse(node.value)
        and "self._paused" in ast.unparse(node.value)
        for node in ast.walk(method)
    )
    return fenced and any(
        isinstance(node, ast.If)
        and ast.unparse(node.test) == "not vad_fenced"
        and any(
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "poll_drain"
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "batch"
            for statement in node.body
            for call in ast.walk(statement)
        )
        for node in ast.walk(method)
    )


def test_scoped_method_set_matches_expected() -> None:
    scoped = _find_scoped_methods()
    assert set(scoped) == EXPECTED_SCOPED_METHODS
    assert _has_poll_guard(scoped["poll"])
    unguarded = ast.parse(ast.unparse(scoped["poll"])).body[0]
    for node in ast.walk(unguarded):
        if isinstance(node, ast.If) and ast.unparse(node.test) == "not vad_fenced":
            node.test = ast.Constant(True)
    assert not _has_poll_guard(unguarded), "Static guard accepted an unfenced drain"
    for name in ("dispatch_operation", "dispatch_capture_operation"):
        text = ast.unparse(scoped[name])
        assert "self.lifecycle.dispatch_operation(" in text
        assert "bind_operation" in text and "release_operation" in text
    text = ast.unparse(scoped["_dispatch_validated"])
    assert "CommandName.FLUSH" in text and "CommandName.MUTE" in text


async def test_every_recorder_touching_on_loop_callback_guards_on_capture_busy() -> (
    None
):
    """Live native lease excludes poll/FLUSH/MUTE during real hardware reopen."""
    entered, release = threading.Event(), threading.Event()
    async with native_pipeline(with_runtime=True) as owner:
        old, batch = owner.audio_recorder, owner._batch
        actual_start = SyntheticInputStream.start

        def blocked_start(stream):
            entered.set()
            assert release.wait(3), "Test did not release synthetic hardware"
            return actual_start(stream)

        with patch.object(SyntheticInputStream, "start", new=blocked_start):
            try:
                handle = owner._runtime.dispatch_capture_operation(
                    OperationKind.ROTATION,
                    lambda token: owner._rotate_segment_transaction(
                        owner._cfg.SEGMENT_DURATION_SECONDS, token=token
                    ),
                )
                assert entered.wait(1)
                assert owner._runtime.lifecycle.active is not None
                with (
                    patch.object(
                        batch._impl, "_poll_drain", wraps=batch._impl._poll_drain
                    ) as drain,
                    patch.object(old, "pause", wraps=old.pause) as pause,
                ):
                    owner.poll()
                    drain.assert_not_called()
                    for name, payload in (
                        (CommandName.FLUSH, {}),
                        (CommandName.MUTE, {"source": "mic", "muted": True}),
                    ):
                        response = owner._runtime.dispatch(
                            RuntimeCommand(name, name.value, payload)
                        )
                        assert not response.ok and response.error_code.value == "busy"
                    pause.assert_not_called()
                assert not owner._mic_muted and owner._segment == 1
                release.set()
                assert handle.wait(3).ok
            finally:
                release.set()
        assert owner._segment == 2 and owner.audio_recorder is not old
        assert old.is_durably_closed and old._writer_thread is None
        assert owner._runtime.lifecycle.active is None
