"""Native watchdog schema, first observation, transitions and clock ordering."""

from __future__ import annotations

import logging
import time

from tests._app_aec_routing_support import _native_aec_observation
from tests.native_pipeline_harness import native_pipeline


def _watchdog_field(message: str, field: str) -> str:
    for token in message.split():
        if token.startswith(f"{field}="):
            return token[len(field) + 1 :]
    raise AssertionError(f"field {field!r} not found in {message!r}")


def _lines(caplog, event):
    return [
        r.getMessage() for r in caplog.records if f"event={event}" in r.getMessage()
    ]


async def test_recover_aec_if_dead_restart_call_log_schema(caplog) -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        old_stream = aec._stream
        before = time.monotonic()
        with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_executor"):
            assert owner.recover_aec_if_dead()
        after = time.monotonic()
        assert owner._aec_capture is aec
        assert aec._stream is not old_stream and old_stream.closed
        lines = _lines(caplog, "restart_call")
        assert len(lines) == 1
        assert _watchdog_field(lines[0], "tag") == "aec"
        t = float(_watchdog_field(lines[0], "t"))
        assert before - 0.001 <= t <= after + 0.001


async def test_first_observation_alive_logs_a_from_none_flip(caplog) -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _native_aec_observation(owner, stale=False)
        assert owner._aec_policy.last_alive_state is None
        with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_executor"):
            for _ in range(4):
                assert not owner.recover_aec_if_dead()
        lines = _lines(caplog, "alive_flip")
        assert len(lines) == 1
        assert _watchdog_field(lines[0], "from") == "None"
        assert _watchdog_field(lines[0], "to") == "True"


async def test_recover_aec_if_dead_alive_flip_log_transition_only(caplog) -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_executor"):
            assert owner.recover_aec_if_dead()
            _native_aec_observation(owner, stale=False)
            assert not owner.recover_aec_if_dead()
            for _ in range(4):
                assert not owner.recover_aec_if_dead()
        lines = _lines(caplog, "alive_flip")
        assert len(lines) == 2
        assert [_watchdog_field(m, "from") for m in lines] == ["None", "False"]
        assert [_watchdog_field(m, "to") for m in lines] == ["False", "True"]
        assert len(_lines(caplog, "restart_call")) == 1
        assert owner._aec_capture is aec


async def test_recover_aec_if_dead_watchdog_log_timestamps_monotonic(caplog) -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_executor"):
            _native_aec_observation(owner)
            assert owner.recover_aec_if_dead()
            _native_aec_observation(owner, stale=False)
            assert not owner.recover_aec_if_dead()
            _native_aec_observation(owner)
            assert owner.recover_aec_if_dead()
        lines = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("watchdog tag=aec")
        ]
        assert len(lines) >= 3
        timestamps = [float(_watchdog_field(m, "t")) for m in lines]
        assert timestamps == sorted(timestamps)
