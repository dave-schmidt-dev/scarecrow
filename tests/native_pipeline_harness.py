"""Actual native capture pipeline with synthetic hardware and neural RPC only.

No recorder, system writer, AEC lifecycle, batch, VAD or transcript method is
replaced. The legacy Textual harness remains available for unmigrated suites.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import numpy as np

from scarecrow.audio_tap import MicTapHandle
from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.config import Config
from tests._native_runtime_support import _fake_stt
from tests.helpers import _read_jsonl, timeout_scale, wait_until_async


class SyntheticInputStream:
    """Hardware seam delivering caller-owned PCM to the production callback."""

    def __init__(self, *, callback, dtype, channels, device=None, **_kwargs):
        self.callback = callback
        self.device = device
        self.dtype = dtype
        self.channels = channels
        self.active = False
        self.active_error = None
        self.closed = False
        self.start_count = self.stop_count = self.close_count = 0

    @property
    def active(self):
        if self.active_error is not None:
            raise self.active_error
        return self._active

    @active.setter
    def active(self, value):
        self._active = value

    def start(self):
        self.start_count += 1
        self.active = True

    def stop(self, ignore_errors=False):
        self.stop_count += 1
        self.active = False

    def close(self):
        self.close_count += 1
        self.closed = True

    def feed(self, pcm, *, in_flight=False):
        # Include callbacks already in flight when native pause stops the stream.
        # The real recorder's paused gate must reject their PCM.
        assert not self.closed and (self.active or in_flight)
        self.callback(pcm, len(pcm), None, None)


class SyntheticAPM:
    """Identity DSP: preserves content; never invokes the neural/hardware APM."""

    def __init__(self, **_kwargs):
        pass

    def process_reverse_stream(self, _frame):
        pass

    def process_stream(self, _frame):
        pass


def _bounded_wait(predicate, description, timeout=10.0):
    """Poll ``predicate`` until true; the deadline scales with the test host.

    The wait returns the moment the predicate holds, so a generous bound only
    matters on a loaded host, where it stops a slow thread from failing a test.
    """
    deadline = time.monotonic() + timeout * timeout_scale()
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {description}")
        time.sleep(0.005)


def _settle_aec(owner):
    queue = owner.aec_capture._queue
    if queue is not None:
        _bounded_wait(lambda: queue.unfinished_tasks == 0, "AEC PCM processing")


def inject_mic_burst(owner, *, amplitude, loud_chunks=5, silent_chunks=13):
    """Feed the real raw callback and aggregate near channel, when present."""
    rec = owner.audio_recorder
    samples = rec._sample_rate // 10
    for level in [amplitude] * loud_chunks + [0] * silent_chunks:
        rec._stream.feed(
            np.full((samples, 1), level, dtype=np.int16),
            in_flight=rec.is_paused,
        )
        aec = owner.aec_capture
        if aec._stream is not None:
            pcm = np.zeros((int(aec._handle.sample_rate) // 10, 2), np.float32)
            pcm[:, 0] = level / 32768.0
            aec._stream.feed(pcm, in_flight=aec.is_suspended)
            _settle_aec(owner)


def inject_sys_burst(owner, *, amplitude, loud_chunks=10, silent_chunks=13):
    """System PCM must traverse the actual aggregate callback/far-sink tee."""
    aec = owner.aec_capture
    assert owner.sys_capture is not None and aec._stream is not None
    samples = int(aec._handle.sample_rate) // 10
    for level in [amplitude] * loud_chunks + [0] * silent_chunks:
        pcm = np.zeros((samples, 2), np.float32)
        pcm[:, 1] = level / 32768.0
        aec._stream.feed(pcm, in_flight=aec.is_suspended)
        _settle_aec(owner)


async def wait_for_event(owner, predicate, *, timeout=2.0):
    """Poll real persisted events and reap actual worker completions."""
    deadline = time.monotonic() + timeout
    while True:
        owner.poll()
        owner.session.force_flush()
        for event in _read_jsonl(owner.session.transcript_path):
            if predicate(event):
                return event
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(0.01)


async def wait_for_sys_archive_acks(owner, timeout: float = 10.0) -> None:
    """Wait until the sys writer has acknowledged every queued archive chunk.

    A drain freezes only acknowledged archive evidence; a chunk still in the
    writer queue stays "archive write not acknowledged" and makes the turn
    partial. On a loaded host the writer thread can lag the injected burst, so
    the drain must not start until the writer has caught up.
    """
    clock = owner.sys_capture._clock

    def acknowledged() -> bool:
        with clock._lock:
            return not clock._tickets

    await wait_until_async(
        acknowledged, timeout, message="sys archive writes were not acknowledged"
    )


def is_transcript(source=None):
    return lambda event: (
        event.get("type") == "transcript"
        and (source is None or event.get("source") == source)
    )


class _DeadlineTimers:
    """Own real lifecycle expiry timers so tests cancel/join their timers only."""

    def __init__(self):
        self.timers = []

    def call_later(self, delay, callback):
        timer = threading.Timer(delay, callback)
        timer.daemon = True
        self.timers.append(timer)
        timer.start()
        return timer


def pipeline_session_root(recordings_dir=None):
    """Return a context manager yielding the synthetic session root.

    A caller-owned ``recordings_dir`` is used as is and creates no directory.
    Otherwise a temporary directory is created inside the suite runner's
    per-run scratch (``SCARECROW_TEST_SCRATCH``), which the runner removes
    even when the test process is killed before its own cleanup runs.
    """
    if recordings_dir is not None:
        return contextlib.nullcontext(str(recordings_dir))
    return tempfile.TemporaryDirectory(
        prefix="scarecrow-native-pipeline-",
        dir=os.environ.get("SCARECROW_TEST_SCRATCH"),
    )


@contextlib.asynccontextmanager
async def native_pipeline(
    *,
    sys_audio=False,
    with_runtime=False,
    mic_muted=False,
    preset_handle=None,
    prepare_aggregate=True,
    aec_open_error=None,
    recordings_dir=None,
    runtime_kwargs=None,
    session_name="2026-01-01_00-00-00",
    start=True,
    raw_only=False,
    aggregate_uid_prefix="synthetic-aggregate-",
    preferences_store=None,
    input_names=("Synthetic PCM",),
):
    """Start/stop real native resources and remove all synthetic session bytes."""
    inventory = [
        {"default_samplerate": 48000, "max_input_channels": 2, "name": name}
        for name in input_names
    ]
    streams = []
    owned_threads = set()
    resources = []
    runtime = None
    deadlines = _DeadlineTimers()

    def stream_factory(**kwargs):
        if kwargs["dtype"] == "float32" and aec_open_error is not None:
            raise aec_open_error
        stream = SyntheticInputStream(**kwargs)
        streams.append(stream)
        # Native mute guards preserve the actual bound callback via @wraps.
        # Resolve that resource even while rotation has not committed its swap.
        callback_owner = inspect.unwrap(kwargs["callback"]).__self__
        resources.append(callback_owner)
        for attribute in ("_writer_thread", "_processing_thread", "_corpus_thread"):
            thread = getattr(callback_owner, attribute, None)
            if thread is not None:
                owned_threads.add(thread)
        if owner.sys_capture is not None:
            resources.append(owner.sys_capture)
        return stream

    def neural_rpc(audio, **kwargs):
        # Record identity at the RPC seam, never guess ownership by thread name.
        owned_threads.add(threading.current_thread())
        return _fake_stt(audio, **kwargs)

    handle = (
        MicTapHandle(
            tap_id=1,
            tap_uuid="synthetic-tap",
            aggregate_id=2,
            aggregate_uid="synthetic-aggregate",
            aggregate_name="Synthetic PCM",
            device_index=3,
            mic_uid="synthetic-mic",
            mic_channels=1,
            tap_channels=1,
            sample_rate=48000,
        )
        if sys_audio
        else None
    )
    allocations = []

    def aggregate_factory(*_args, **_kwargs):
        if handle is None:
            return None
        serial = len(allocations) + 1
        allocated = replace(
            handle,
            tap_id=serial * 2 - 1,
            aggregate_id=serial * 2,
            tap_uuid=f"synthetic-tap-{serial}",
            aggregate_uid=f"{aggregate_uid_prefix}{serial}",
            mic_uid=_kwargs.get("mic_uid", _args[0] if _args else handle.mic_uid),
        )
        allocations.append(allocated)
        return allocated

    with pipeline_session_root(recordings_dir) as session_root:
        cfg = Config()
        root = Path(session_root)
        cfg.DEFAULT_RECORDINGS_DIR = root
        cfg.AEC_CAPTURE_CORPUS = False
        cfg.MIC_GAIN = cfg.SYS_GAIN = 1.0
        # Retain the real poll thread but make explicit owner.poll() deterministic.
        cfg.VAD_POLL_INTERVAL_MS = 60000
        with (
            patch("sounddevice.InputStream", side_effect=stream_factory),
            patch(
                "sounddevice.query_devices",
                side_effect=lambda *args, **kwargs: (
                    inventory[args[0] if args and isinstance(args[0], int) else 0]
                    if args or kwargs
                    else inventory
                ),
            ),
            patch(
                "scarecrow.capture_factories.aggregate_factory",
                side_effect=aggregate_factory
                if prepare_aggregate
                else lambda *_args, **_kwargs: None,
            ),
            patch(
                "scarecrow.aec_capture.capture.create_mic_tap_aggregate",
                side_effect=aggregate_factory,
            ),
            patch("scarecrow.aec_capture.capture.destroy_mic_tap_aggregate"),
            patch("livekit.rtc.AudioProcessingModule", SyntheticAPM),
            patch("scarecrow.transcriber.client.stt_pcm", side_effect=neural_rpc),
        ):
            factory_options = {}
            if raw_only:
                from scarecrow.capture_factories import CaptureFactories

                factory_options["factories"] = replace(
                    CaptureFactories.defaults(),
                    aggregate_factory=lambda *_args, **_kwargs: None,
                    aec_factory=lambda **_kwargs: None,
                )
            owner = HeadlessCaptureExecutor(
                cfg=cfg,
                sys_audio=sys_audio,
                mic_muted=mic_muted,
                mic_tap_handle=preset_handle,
                preferences_store=preferences_store,
                **factory_options,
            )
            primary_error = None
            try:
                payload = {"recordings_dir": str(root), "name": session_name}
                if with_runtime:
                    from scarecrow.native_runtime import (
                        CommandName,
                        RuntimeCommand,
                        RuntimeCoordinator,
                    )

                    runtime = RuntimeCoordinator(
                        capture=owner,
                        recordings_root=root,
                        operation_scheduler=deadlines,
                        **(runtime_kwargs or {}),
                    )
                    if start:
                        response = runtime.dispatch(
                            RuntimeCommand(
                                CommandName.START, "synthetic-start", payload
                            )
                        )
                        assert response.ok, response.error
                elif start:
                    owner.start(payload)
                resources.extend(
                    (owner.audio_recorder, owner.sys_capture, owner.aec_capture)
                )
                # Retain startup identities before a body-level stop clears them.
                for resource in resources:
                    for attribute in (
                        "_writer_thread",
                        "_processing_thread",
                        "_corpus_thread",
                    ):
                        thread = getattr(resource, attribute, None)
                        if thread is not None:
                            owned_threads.add(thread)
                if owner._poll_thread is not None:
                    owned_threads.add(owner._poll_thread)
                yield owner
            except BaseException as exc:
                primary_error = exc
                raise
            finally:
                # Snapshot handles before production teardown clears projections.
                resources.extend(
                    (owner.audio_recorder, owner.sys_capture, owner.aec_capture)
                )
                for resource in resources:
                    for attribute in (
                        "_writer_thread",
                        "_processing_thread",
                        "_corpus_thread",
                    ):
                        thread = getattr(resource, attribute, None)
                        if thread is not None:
                            owned_threads.add(thread)
                for attribute in (
                    "_poll_thread",
                    "_pause_drain_thread",
                    "_pipeline_thread",
                ):
                    thread = getattr(owner, attribute, None)
                    if thread is not None:
                        owned_threads.add(thread)
                cleanup_errors = []
                if runtime is not None:
                    owned_threads.update(runtime.lifecycle._executor._threads)
                    try:
                        runtime.shutdown()
                    except BaseException as exc:
                        cleanup_errors.append(exc)
                    finally:
                        runtime.lifecycle.close()
                    for timer in deadlines.timers:
                        timer.cancel()
                        owned_threads.add(timer)
                try:
                    if owner._recording:
                        owner.stop()
                except BaseException as exc:
                    cleanup_errors.append(exc)
                try:
                    owner.close_capture_controls()
                except BaseException as exc:
                    cleanup_errors.append(exc)
                try:
                    if owner.session is not None:
                        owner.session.release_active_marker()
                except BaseException as exc:
                    cleanup_errors.append(exc)
                for thread in owned_threads:
                    try:
                        thread.join(timeout=2.0)
                    except BaseException as exc:
                        cleanup_errors.append(exc)
                leaked = [thread.name for thread in owned_threads if thread.is_alive()]
                if leaked:
                    cleanup_errors.append(
                        AssertionError(f"Pipeline thread leaked: {leaked}")
                    )
                if not all(stream.closed for stream in streams):
                    cleanup_errors.append(AssertionError("InputStream leaked"))
                if primary_error is not None:
                    for error in cleanup_errors:
                        primary_error.add_note(f"Native pipeline cleanup: {error!r}")
                elif cleanup_errors:
                    first, *remaining = cleanup_errors
                    for error in remaining:
                        first.add_note(f"Native pipeline cleanup: {error!r}")
                    raise first
