"""Every actual native AEC warm-up reset emits the watchdog start schema."""

from __future__ import annotations

import ast
import logging
import re

import pytest

from tests.native_pipeline_harness import native_pipeline
from tests.python_source import class_methods, module_text

EXPECTED_REASONS = {
    "cold_start",
    "resume",
    "unmute",
    "input_switch",
    "switch_rollback",
    "tier1_restart",
    "recovery",
    "topology_refresh",
}
ALLOWED_ASSIGNERS = {"__init__", "_stamp_aec_started"}


def _methods_assigning_started_at(methods):
    found = set()
    for item in methods:
        for node in ast.walk(item):
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            else:
                continue
            if any(
                isinstance(target, ast.Attribute)
                and target.attr == "_aec_liveness_started_at"
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
                for target in targets
            ):
                found.add(item.name)
    return found


def test_aec_started_at_assigned_only_via_stamp_helper():
    methods = class_methods("scarecrow/capture_executor", "HeadlessCaptureExecutor")
    assert {"_start_controlled_source", "_resume_system_boundary"} <= {
        method.name for method in methods
    }, "Clock guard must include native owner method aliases as well as bases"
    unexpected = sorted(_methods_assigning_started_at(methods) - ALLOWED_ASSIGNERS)
    assert not unexpected, (
        f"Native methods {unexpected} reset the AEC warm-up clock silently; "
        "call _stamp_aec_started so watchdog event=start remains measurable"
    )


def test_stamp_reason_strings_match_expected_set():
    source = module_text("scarecrow/capture_executor")
    found = set(re.findall(r'_stamp_aec_started\(\s*"([a-z0-9_]+)"', source))
    assert found == EXPECTED_REASONS


async def test_stamp_sets_clock_and_logs_watchdog_schema(caplog, monkeypatch):
    async with native_pipeline(sys_audio=True) as owner:
        owner._elapsed = 42
        monkeypatch.setattr(owner, "_monotonic", lambda: 1234.5678)
        with caplog.at_level(logging.DEBUG):
            owner._stamp_aec_started("cold_start")
        assert owner._aec_liveness_started_at == 1234.5678
        matching = [
            r.getMessage() for r in caplog.records if "event=start" in r.getMessage()
        ]
        assert len(matching) == 1
        message = matching[0]
        assert "watchdog tag=aec event=start" in message
        assert "reason=cold_start" in message and "t=1234.568" in message
        assert "elapsed=42" in message


async def test_stamp_honors_explicit_at_for_tier1_restart(caplog, monkeypatch):
    async with native_pipeline(sys_audio=True) as owner:
        monkeypatch.setattr(owner, "_monotonic", pytest_fail_if_called)
        with caplog.at_level(logging.DEBUG):
            owner._stamp_aec_started("tier1_restart", at=999.25)
        assert owner._aec_liveness_started_at == 999.25
        message = next(
            r.getMessage() for r in caplog.records if "event=start" in r.getMessage()
        )
        assert "reason=tier1_restart" in message and "t=999.250" in message
        # Teardown consumes the clock; the no-reread assertion is scoped to stamping.
        monkeypatch.undo()


def pytest_fail_if_called():
    raise AssertionError("AEC stamp re-read its clock despite explicit at=")


def _starts(caplog, reason=None):
    return [
        record
        for record in caplog.records
        if record.name == "scarecrow.capture_executor"
        and "watchdog tag=aec event=start " in record.getMessage()
        and (reason is None or f"reason={reason} " in record.getMessage())
    ]


def _parse_records(caplog, tmp_path):
    from scripts.analyze_aec_warmup import parse_log

    formatter = logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
    path = tmp_path / "native-aec.log"
    path.write_text("\n".join(formatter.format(r) for r in caplog.records) + "\n")
    return parse_log(path)


def _dispatch(owner, command):
    from scarecrow.native_runtime import CommandName, RuntimeCommand

    return owner._runtime.dispatch(RuntimeCommand(CommandName(command), command, {}))


async def test_admitted_native_start_alive_logs_parse_expected_warmup(
    caplog, monkeypatch, tmp_path
):
    from tests.native_pipeline_harness import inject_mic_burst

    async with native_pipeline(sys_audio=True, with_runtime=True, start=False) as owner:
        now = [100.0]
        monkeypatch.setattr(owner, "_monotonic", lambda: now[0])
        with caplog.at_level(logging.DEBUG):
            assert _dispatch(owner, "start").ok
            aec = owner.aec_capture
            assert aec._handle is not None and aec._stream.active
            inject_mic_burst(owner, amplitude=0.25)
            now[0] = 102.5
            assert aec.is_alive and aec.has_received_callback
            assert not owner.recover_aec_if_dead()
        assert len(_starts(caplog, "cold_start")) == 1
        (observed,) = _parse_records(caplog, tmp_path)
        assert observed.reason == "cold_start" and observed.anchor == "watchdog"
        assert observed.duration == 2.5
        monkeypatch.undo()


async def test_native_raw_only_start_and_resume_emit_no_aec_start(caplog):
    async with native_pipeline(raw_only=True, with_runtime=True, start=False) as owner:
        with caplog.at_level(logging.DEBUG):
            assert _dispatch(owner, "start").ok
            assert owner.aec_capture is None and owner.audio_recorder._stream.active
            assert _dispatch(owner, "pause").ok
            assert _dispatch(owner, "resume").ok
        assert owner.audio_recorder._stream.active and owner.aec_capture is None
        assert owner._aec_liveness_started_at > 0
        assert not _starts(caplog)


async def test_native_resume_failure_does_not_emit_start_or_repeat_clock(
    caplog, monkeypatch
):
    from unittest.mock import patch

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert _dispatch(owner, "pause").ok
        calls = []
        monkeypatch.setattr(owner, "_monotonic", lambda: calls.append(211.0) or 211.0)
        owner._aec_policy.recovery_failures = 2
        owner._aec_policy.abandoned = True
        caplog.clear()
        with (
            caplog.at_level(logging.DEBUG),
            patch.object(
                owner.audio_recorder._stream,
                "start",
                side_effect=OSError("resume open"),
            ),
        ):
            response = _dispatch(owner, "resume")
        assert not response.ok and "resume open" in str(response.error)
        assert not _starts(caplog, "resume")
        assert owner._aec_liveness_started_at == 211.0
        assert owner.aec_capture._mic_paused and owner.aec_capture._far_paused
        assert owner._aec_policy.recovery_failures == 2 and owner._aec_policy.abandoned
        # Existing early started_at, stamp, and liveness reset each consume once.
        assert len(calls) == 3
        monkeypatch.undo()


async def test_native_resume_expired_admission_does_not_emit_start(caplog):
    import threading
    from unittest.mock import patch

    from scarecrow.capture_lifecycle import OperationKind
    from tests.native_pipeline_harness import _bounded_wait

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert _dispatch(owner, "pause").ok
        raw, aec = owner.audio_recorder, owner.aec_capture
        entered, release = threading.Event(), threading.Event()
        start = raw._stream.start

        def blocked_start():
            entered.set()
            assert release.wait(2)
            start()

        caplog.clear()
        with (
            caplog.at_level(logging.DEBUG),
            patch.object(raw._stream, "start", blocked_start),
        ):
            operation = owner._runtime.dispatch_capture_operation(
                OperationKind.COMMAND,
                lambda _token: owner.resume(),
                operation_id="expired-resume",
            )
            try:
                assert entered.wait(1)
                early_clock = owner._aec_liveness_started_at
                assert owner._runtime.lifecycle.expire(operation.operation_id)
            finally:
                release.set()
            _bounded_wait(
                lambda: owner.operation_token(operation.operation_id) is None,
                "resume worker exit",
            )
        assert not operation.wait(0).ok and not _starts(caplog, "resume")
        assert early_clock > 0 and owner._aec_liveness_started_at == early_clock
        assert aec._mic_paused and aec._far_paused
        assert owner.audio_recorder is raw and owner.aec_capture is aec
        assert any(
            item.resource is raw
            for item in owner._resource_graph.quarantined().values()
        ), "Expired admission must retain the exact late-open raw source"
        stream = raw._stream
        assert stream.active and not raw.is_durably_closed
    assert stream.closed and raw.is_durably_closed


async def test_native_admitted_resume_emits_existing_early_clock_after_source_success(
    caplog, monkeypatch
):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert _dispatch(owner, "pause").ok
        aec = owner.aec_capture
        owner._aec_policy.recovery_failures = 2
        owner._aec_policy.last_alive_state = True
        owner._aec_policy.alive_since = 10.0
        calls = []
        monkeypatch.setattr(owner, "_monotonic", lambda: calls.append(321.0) or 321.0)
        observed = []

        class ResumeObserver(logging.Handler):
            def emit(self, record):
                if "event=start reason=resume " in record.getMessage():
                    observed.append((aec._mic_paused, aec._far_paused, len(calls)))

        observer = ResumeObserver()
        logger = logging.getLogger("scarecrow.capture_executor")
        caplog.clear()
        logger.addHandler(observer)
        try:
            with caplog.at_level(logging.DEBUG):
                assert _dispatch(owner, "resume").ok
        finally:
            logger.removeHandler(observer)
        assert observed == [(False, False, 3)]
        (record,) = _starts(caplog, "resume")
        assert "t=321.000" in record.getMessage()
        assert owner._aec_liveness_started_at == 321.0 and owner.aec_capture is aec
        assert not aec._mic_paused and not aec._far_paused
        assert owner._aec_policy.recovery_failures == 2
        assert owner._aec_policy.last_alive_state is True
        assert owner._aec_policy.alive_since is None
        # Emission must use the early stamp, not consume another clock reading.
        assert len(calls) == 3
        monkeypatch.undo()


@pytest.mark.parametrize("mode", ["failed", "expired"])
async def test_native_failed_or_expired_start_emits_no_success_start(caplog, mode):
    import inspect
    import threading
    from unittest.mock import patch

    import sounddevice as sd

    from scarecrow.capture_lifecycle import OperationKind
    from tests.native_pipeline_harness import _bounded_wait

    async with native_pipeline(sys_audio=True, with_runtime=True, start=False) as owner:
        factory = sd.InputStream.side_effect
        entered, release = threading.Event(), threading.Event()
        sources = []

        def open_stream(**kwargs):
            if kwargs["dtype"] == "float32" and mode == "failed":
                raise OSError("AEC start open")
            stream = factory(**kwargs)
            if kwargs["dtype"] == "float32":
                sources.append(inspect.unwrap(kwargs["callback"]).__self__)
                start = stream.start

                def blocked_start():
                    entered.set()
                    assert release.wait(2)
                    start()

                stream.start = blocked_start
            return stream

        with (
            caplog.at_level(logging.DEBUG),
            patch.object(sd.InputStream, "side_effect", open_stream),
        ):
            if mode == "failed":
                response = _dispatch(owner, "start")
                # Typed AEC start retains healthy raw fallback after proven cleanup.
                assert response.ok and owner.audio_recorder._stream.active
                assert owner.aec_capture._stream is None
                assert owner.aec_capture._terminal_outcome.ok
                assert any(
                    r.levelno == logging.ERROR
                    and r.exc_info
                    and isinstance(r.exc_info[1], OSError)
                    and str(r.exc_info[1]) == "AEC start open"
                    for r in caplog.records
                )
            else:
                operation = owner._runtime.dispatch_capture_operation(
                    OperationKind.START,
                    lambda _token: owner.start({}),
                    operation_id="expired-start",
                )
                try:
                    assert entered.wait(1)
                    assert owner._runtime.lifecycle.expire(operation.operation_id)
                finally:
                    release.set()
                _bounded_wait(
                    lambda: owner.operation_token(operation.operation_id) is None,
                    "start worker exit",
                )
                assert not operation.wait(0).ok
                assert sources[0]._terminal_outcome.ok
        assert not _starts(caplog)
        if mode == "expired":
            assert not owner._recording and owner._poll_thread is None
            assert owner.aec_capture is None and owner.audio_recorder is None
        else:
            assert owner._recording and owner._stt_source() is owner.audio_recorder


async def test_failed_tier1_then_real_replacement_logs_only_admitted_fresh_start(
    caplog, monkeypatch, tmp_path
):
    from tests._app_aec_routing_support import (
        _native_aec_observation,
        _native_aec_open_failures,
    )
    from tests.native_pipeline_harness import inject_mic_burst

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = _native_aec_observation(owner)
        aggregate = old._handle
        failure, opens = _native_aec_open_failures()
        caplog.clear()
        with caplog.at_level(logging.DEBUG), failure:
            assert owner.recover_aec_if_dead()
            fresh = owner.aec_capture
            assert fresh is not old and fresh._handle is aggregate
            assert old._terminal_outcome.ok and len(opens) == 2
            clock = owner._aec_liveness_started_at
            monkeypatch.setattr(owner, "_monotonic", lambda: clock + 1.75)
            inject_mic_burst(owner, amplitude=0.25)
            assert not owner.recover_aec_if_dead()
        assert (
            not _starts(caplog, "tier1_restart")
            and len(_starts(caplog, "recovery")) == 1
        )
        (observed,) = _parse_records(caplog, tmp_path)
        assert observed.reason == "recovery" and observed.duration == pytest.approx(
            1.75, abs=0.001
        )
        assert owner._aec_policy.alive_since == clock + 1.75
        monkeypatch.undo()


async def test_failed_native_replacement_emits_no_success_start(caplog):
    from tests._app_aec_routing_support import (
        _native_aec_observation,
        _native_aec_open_failures,
    )

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = _native_aec_observation(owner)
        failure, opens = _native_aec_open_failures(all_opens=True)
        caplog.clear()
        with caplog.at_level(logging.DEBUG), failure:
            assert not owner.recover_aec_if_dead()
        assert len(opens) == 2 and not _starts(caplog)
        assert owner.aec_capture is old and old._handle is None and old._stream is None
        assert owner._stt_source() is owner.audio_recorder
        retained = owner._resource_graph.quarantined().values()
        assert any(item.resource is old for item in retained)
        assert any(
            item.name.endswith("fresh-aec") and item.resource is not old
            for item in retained
        )
