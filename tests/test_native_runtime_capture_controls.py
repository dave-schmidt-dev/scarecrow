"""Typed capture-control failures and state transitions."""

from __future__ import annotations

import pytest

from scarecrow.capture_executor import CaptureExecutor, RuntimeCommandError
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import RuntimeErrorCode, RuntimeState
from tests._native_runtime_support import command


def _raise(error: Exception):
    def fail(*_args, **_kwargs):
        raise error

    return fail


def test_missing_capture_control_is_typed_as_unavailable() -> None:
    capture = CaptureExecutor()

    with pytest.raises(RuntimeCommandError) as raised:
        capture.input_devices()

    assert raised.value.code is RuntimeErrorCode.UNAVAILABLE


def test_typed_capture_failure_uses_its_code_for_arbitrary_message() -> None:
    capture = CaptureExecutor(
        input_devices=_raise(
            RuntimeCommandError(RuntimeErrorCode.STALE, "source rejected the query")
        )
    )
    runtime = RuntimeCoordinator(capture=capture)

    response = runtime.dispatch(command("input_devices", "typed-stale"))

    assert not response.ok
    assert response.error_code is RuntimeErrorCode.STALE


def test_typed_capture_failure_with_busy_message_keeps_its_code() -> None:
    capture = CaptureExecutor(
        input_devices=_raise(
            RuntimeCommandError(RuntimeErrorCode.UNAVAILABLE, "inventory is busy")
        )
    )
    runtime = RuntimeCoordinator(capture=capture)

    response = runtime.dispatch(command("input_devices", "busy-inventory"))

    assert not response.ok
    assert response.error_code is RuntimeErrorCode.UNAVAILABLE


def test_failed_read_only_input_devices_keeps_runtime_state() -> None:
    capture = CaptureExecutor(input_devices=_raise(LookupError("inventory failed")))
    runtime = RuntimeCoordinator(capture=capture)
    initial_state = runtime.state

    response = runtime.dispatch(command("input_devices", "failed-inventory"))

    assert not response.ok
    assert runtime.state is initial_state


def test_failed_switch_input_moves_runtime_to_error() -> None:
    capture = CaptureExecutor(switch_input=_raise(LookupError("switch failed")))
    runtime = RuntimeCoordinator(capture=capture)
    runtime._state = RuntimeState.RECORDING

    response = runtime.dispatch(command("switch_input", "failed-switch", device_id=1))

    assert not response.ok
    assert runtime.state is RuntimeState.ERROR
