"""Shared segment-rotation transaction primitives.

The TUI and native poller have different scheduling surfaces, but their
rotation boundary is the same transaction: stop the outgoing mic, prepare the
replacement pair, commit the boundary and graph swap, or stop every prepared
resource when the result is stale or the commit fails.  This module contains
that shared transaction vocabulary without importing a concrete audio class.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from scarecrow.capture_lifecycle import OperationKind, OperationToken

log = logging.getLogger(__name__)


@dataclass(slots=True)
class BuiltRecorders:
    """Prepared replacement resources for one segment."""

    mic_recorder: object | None
    sys_capture: object | None


RotationWorker = Callable[..., BuiltRecorders]


class RotationStaleError(RuntimeError):
    """A prepared rotation no longer owns the current lifecycle lease."""


class RotationTransaction:
    """Prepare, commit, or roll back one segment replacement.

    The transaction deliberately does not own presentation state.  Adapters
    provide the worker body and perform their surface-specific atomic swap
    while holding their owner lock or event-loop turn.
    """

    def __init__(
        self,
        *,
        old_mic_recorder: object | None,
        old_sys_capture: object | None,
        worker: RotationWorker,
        next_segment: int,
        mic_device_id: int | None,
    ) -> None:
        self.old_mic_recorder = old_mic_recorder
        self.old_sys_capture = old_sys_capture
        self._worker = worker
        self.next_segment = next_segment
        self.mic_device_id = mic_device_id
        self.prepared: BuiltRecorders | None = None
        self.committed = False
        self.rolled_back = False

    def prepare(self) -> BuiltRecorders:
        """Stop the outgoing mic and build the replacement resources."""
        self.prepared = self._worker(
            self.old_mic_recorder,
            self.old_sys_capture,
            self.next_segment,
            self.mic_device_id,
        )
        return self.prepared

    def commit(self) -> BuiltRecorders:
        """Mark prepared resources as owned by the committed graph."""
        if self.prepared is None:
            raise RuntimeError("rotation cannot commit before prepare")
        if self.rolled_back:
            raise RuntimeError("rotation cannot commit after rollback")
        self.committed = True
        return self.prepared

    def rollback(self) -> None:
        """Stop every replacement resource not transferred by commit."""
        if self.committed or self.rolled_back:
            return
        self.rolled_back = True
        prepared = self.prepared
        if prepared is None:
            return
        for name, resource in (
            ("mic", prepared.mic_recorder),
            ("system", prepared.sys_capture),
        ):
            stop = getattr(resource, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    log.exception("Failed to roll back %s rotation resource", name)


def finalize_rotation_worker(
    old_mic_recorder: object | None,
    old_sys_capture: object | None,
    build_recorders: Callable[..., tuple[object | None, object | None]],
    next_seg: int,
    mic_device_id: int | None,
) -> BuiltRecorders:
    """Run the blocking prepare half of a segment rotation."""
    if old_mic_recorder:
        try:
            old_mic_recorder.stop()
        except Exception:
            log.exception("Failed to stop mic recorder during rotation")
    mic_recorder, sys_capture = build_recorders(next_seg, mic_device_id=mic_device_id)
    return BuiltRecorders(mic_recorder=mic_recorder, sys_capture=sys_capture)


__all__ = [
    "BuiltRecorders",
    "RotationStaleError",
    "RotationTransaction",
    "finalize_rotation_worker",
]


# TUI rotation effects receive the app adapter explicitly.
def _rotate_segment(app) -> None:
    """Begin segment rotation — drain buffers and submit for transcription.

    Uses a non-blocking two-phase approach to avoid freezing the UI:
    1. Drain audio buffers and submit for transcription
    2. Poll until transcription is done, then finalize (swap recorders)
    """
    if app._runtime_capture.resource_view.session is None:
        return

    app._capture_busy = True

    log.info(
        "Rotating segment %d → %d at elapsed=%ds",
        app._current_segment,
        app._current_segment + 1,
        app._elapsed,
    )

    # 1+2. Reap already-completed futures to free submit slots, then
    #    hard-drain all buffered audio and submit for transcription
    #    (drain_buffer, not drain_to_silence — we want everything).
    #    Sys submits before mic so its text is in the echo filter before
    #    mic is checked (mirrors _on_vad_poll's sys-before-mic ordering).
    app._batch.boundary_drain(
        app._stt_mic_source(), app._runtime_capture.resource_view.system, app._elapsed
    )

    # 3. Poll for flush completion (non-blocking)
    app._rotation_poll_count = 0
    app.set_timer(0.1, lambda: _poll_rotation_flush(app))


def _finalize_rotation(app) -> None:
    """Admit and complete the segment rotation transaction."""
    from scarecrow import capture

    if app._runtime_capture.resource_view.session is None:
        app._capture_busy = False
        return

    old_mic_recorder = app._runtime_capture.resource_view.mic
    old_sys_capture = app._runtime_capture.resource_view.system
    mic_device_id = app._mic_device_id
    next_seg = app._current_segment + 1

    aggregate_sample_rate = capture._aggregate_sample_rate(app)
    # Keep the migration guard authoritative until device/AEC rebuilds
    # also move under lifecycle admission.
    app._lifecycle_epoch += 1
    guard_generation = app._lifecycle_epoch

    def build_recorders(*args, **kwargs):
        return app._build_recorders_for_segment(
            *args, aggregate_sample_rate=aggregate_sample_rate, **kwargs
        )

    def rotation_worker(
        old_mic,
        old_sys,
        next_segment,
        next_device,
    ):
        return capture.finalize_rotation_worker(
            old_mic,
            old_sys,
            build_recorders,
            next_segment,
            next_device,
        )

    transaction = RotationTransaction(
        old_mic_recorder=old_mic_recorder,
        old_sys_capture=old_sys_capture,
        worker=rotation_worker,
        next_segment=next_seg,
        mic_device_id=mic_device_id,
    )

    def _blocking(token: OperationToken):
        built = transaction.prepare()
        commit_done = threading.Event()
        commit_error: list[BaseException] = []

        def _commit_on_loop() -> None:
            try:
                active = app._runtime_owner.lifecycle.active
                operation_current = active is not None and (
                    active.token.operation_id == token.operation_id
                    and not active.expired
                )
                if (
                    app._runtime_capture.resource_view.session is None
                    or app._lifecycle_epoch != guard_generation
                    or not operation_current
                ):
                    log.info("Segment rotation result stale; discarding install")
                    raise RotationStaleError("segment rotation lease is stale")
                app._runtime_capture.resource_view.session.write_segment_boundary(
                    app._current_segment, app._elapsed
                )
                app._current_segment = next_seg
                app._runtime_capture.update_resources(
                    mic=built.mic_recorder,
                    system=built.sys_capture,
                )
                # The graph swap is the transaction's atomic commit. Any
                # follow-up effect below may fail, but must not roll back
                # pointers that now own these resources.
                transaction.commit()
                app._plane.set_far_sink_target(built.sys_capture)
                app._plane.stop_replaced_sys_capture_off_loop(
                    old_sys_capture,
                    built.sys_capture,
                    label="finalize_rotation",
                )
                if (
                    app._mic_muted
                    and app._runtime_capture.resource_view.mic is not None
                ):
                    app._runtime_capture.resource_view.mic.pause()
                if (
                    app._sys_muted
                    and app._runtime_capture.resource_view.system is not None
                ):
                    app._runtime_capture.resource_view.system.pause()
                app._batch.reset_windows(app._elapsed)
                app._last_divider_elapsed = app._elapsed - app._cfg.DIVIDER_INTERVAL
                app._emit_banner(
                    f"segment {app._current_segment} ({app._elapsed // 60}m)"
                )
                log.info(
                    "Segment rotation complete → segment %d",
                    app._current_segment,
                )
            except BaseException as exc:
                commit_error.append(exc)
                log.exception("Segment rotation failed")
            finally:
                app._capture_busy = False
                commit_done.set()

        app.call_from_thread(_commit_on_loop)
        timeout = max(0.1, token.deadline - time.monotonic())
        if not commit_done.wait(timeout):
            transaction.rollback()
            raise TimeoutError("segment rotation commit timed out")
        if commit_error:
            transaction.rollback()
            raise commit_error[0]
        if not transaction.committed:
            transaction.rollback()
        return built

    def _complete(outcome) -> None:
        if not outcome.ok:
            app.call_from_thread(lambda: _clear_capture_busy(app))

    app._runtime_owner.dispatch_capture_operation(
        OperationKind.ROTATION,
        _blocking,
        operation_id=f"rotation-{time.monotonic_ns()}",
        metadata={"segment": next_seg, "elapsed": app._elapsed},
        on_complete=_complete,
    )


def _poll_rotation_flush(app) -> None:
    """Check if segment rotation flush transcriptions are complete."""
    try:
        app._rotation_poll_count += 1
        if app._batch.snapshot.active_count:
            if app._rotation_poll_count < app._ROTATION_POLL_LIMIT:
                app.set_timer(0.1, lambda: _poll_rotation_flush(app))
                return
            log.warning(
                "Rotation flush timed out after %ds",
                app._rotation_poll_count // 10,
            )
        # Reap the completed futures
        app._batch.reap()
        # Schedule finalization after a short delay so that queued
        # call_from_thread callbacks (_record_transcript) are processed
        # by the event loop before we write the boundary event.
        app.set_timer(0.05, lambda: _finalize_rotation(app))
    except Exception:
        log.exception("Rotation flush poll failed; aborting rotation")
        app._capture_busy = False


rotate_segment = _rotate_segment
finalize_rotation = _finalize_rotation
poll_rotation_flush = _poll_rotation_flush


def _clear_capture_busy(app) -> None:
    app._capture_busy = False
