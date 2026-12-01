"""Shared helpers and fixtures for the test_native_runtime_* test modules."""

from __future__ import annotations

from dataclasses import replace
from typing import NamedTuple

import numpy as np

from scarecrow.batch_jobs.models import (
    BatchLossLedger,
    BatchLossSnapshot,
    BatchSnapshot,
)
from scarecrow.capture_factories import CaptureFactories
from scarecrow.native_runtime import (
    CommandName,
    RuntimeCommand,
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
)


class FakeCapture:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def start(self, payload) -> object:
        self.calls.append(("start", dict(payload)))
        return "capture-1"

    def pause(self) -> object:
        self.calls.append(("pause", None))
        return None

    def resume(self) -> object:
        self.calls.append(("resume", None))
        return None

    def stop(self) -> object:
        self.calls.append(("stop", None))
        return "closed"

    def discard(self) -> object:
        self.calls.append(("discard", None))
        return "discarded"

    def set_meeting_type(self, meeting_type: str) -> object:
        self.calls.append(("set_meeting_type", meeting_type))
        return {"meeting_type": meeting_type}


class _HeadlessSession:
    def __init__(self, tmp_path) -> None:
        self.session_dir = tmp_path / "session"
        self.session_dir.mkdir()
        self.audio_path = self.session_dir / "audio.wav"
        self.audio_sys_path = self.session_dir / "audio_sys.wav"
        self.events: list[dict] = []
        self.finalized = False
        self.released = False
        self.pending_name = None
        self.flushes = 0
        self.boundaries: list[dict] = []

    def audio_path_for_segment(self, segment) -> object:
        return self.session_dir / f"audio_seg{segment}.wav"

    def audio_sys_path_for_segment(self, segment) -> object:
        return self.session_dir / f"audio_sys_seg{segment}.wav"

    def append_event(self, event) -> bool:
        self.events.append(event)
        return True

    def set_pending_name(self, name) -> None:
        self.pending_name = name

    def force_flush(self) -> None:
        self.flushes += 1

    def write_end_header(self) -> None:
        self.events.append({"type": "session_end"})

    def write_segment_boundary(self, segment: int, elapsed: int) -> None:
        self.boundaries.append(
            {"type": "segment_boundary", "segment": segment, "elapsed": elapsed}
        )
        self.events.append(
            {"type": "segment_boundary", "segment": segment, "elapsed": elapsed}
        )

    def finalize(self) -> None:
        self.finalized = True

    def pending_rename_target(self) -> None:
        """The injected unit session does not model deferred filesystem relocation."""
        return None

    def finalize_rename(self) -> None:
        """Explicit injected unit-session seam: no deferred rename is modeled."""

    def release_active_marker(self) -> None:
        self.released = True


class _HeadlessResource:
    def __init__(self, *, alive: bool = True) -> None:
        self.started = False
        self.stopped = False
        self.paused = False
        self.peak_level = 0.25
        self.is_alive = alive
        self.has_received_callback = alive
        self.buffer_seconds = 0.0
        self.drains = 0

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def pause(self, **_kwargs) -> None:
        self.paused = True

    def resume(self, **_kwargs) -> None:
        self.paused = False

    def ingest_frames(self, _frames) -> None:
        pass

    def drain_to_silence(self) -> None:
        self.drains += 1


def _unit_capture_factories():
    """Keep native unit resources hardware-free at the aggregate factory seam."""
    return replace(
        CaptureFactories.defaults(), aggregate_factory=lambda *_args, **_kwargs: None
    )


def _batch_snapshot(active_count=0):
    """Project the fake's controlled readiness onto the actual public API."""
    return BatchSnapshot(
        generation=0,
        pending_futures=(),
        pending_count=active_count,
        active_count=active_count,
        mic_busy=bool(active_count),
        sys_busy=False,
        mic_window_start=0,
        sys_window_start=0,
        low_floor_streak=0,
        low_floor_pending_count=0,
        low_floor_pending_elapsed=None,
        loss=BatchLossSnapshot(**BatchLossLedger().as_dict()),
    )


class _HeadlessBatch:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.ignore_results = False
        self.pause_sources: list[tuple[object, object]] = []

    @property
    def snapshot(self) -> BatchSnapshot:
        return _batch_snapshot()

    def poll_drain(self, _mic, _system, _elapsed) -> None:
        self.calls.append("poll")

    def pause_drain(self, _mic, _system, _elapsed) -> None:
        self.calls.append("pause-drain")
        self.pause_sources.append((_mic, _system))

    def flush_final(self, _mic, _system, *, include_ui) -> None:
        assert include_ui is False
        self.calls.append("flush")

    def set_ignore_results(self, value) -> None:
        self.ignore_results = bool(value)
        self.calls.append(f"ignore={value}")

    def shutdown(self, *, wait) -> None:
        assert wait is True
        self.calls.append("shutdown")


class _RotatingHeadlessBatch(_HeadlessBatch):
    """Batch fake exposing the TUI rotation seams (`BatchCoordinator`)."""

    def __init__(self) -> None:
        super().__init__()
        self.boundary_drain_calls: list[tuple[object, object, int]] = []
        self.reap_count = 0
        self.reset_windows_calls: list[int] = []
        self.both_done_result = True

    def boundary_drain(self, mic, system, elapsed, *, check_busy=False) -> None:
        self.calls.append("boundary-drain")
        self.boundary_drain_calls.append((mic, system, elapsed))

    @property
    def snapshot(self) -> BatchSnapshot:
        # Preserve the existing observer/blocked-job seam used by these units;
        # production now reads active_count rather than the removed method.
        return _batch_snapshot(0 if self.both_done() else 1)

    def both_done(self) -> bool:
        self.calls.append("both-done")
        return self.both_done_result

    def reap(self) -> None:
        self.calls.append("reap")
        self.reap_count += 1

    def reset_windows(self, elapsed: int) -> None:
        self.calls.append("reset-windows")
        self.reset_windows_calls.append(elapsed)

    def pending(self) -> list:
        return []


class _HeadlessTranscriber:
    is_ready = True

    def bind(self, _bindings) -> None:
        pass

    def shutdown(self) -> None:
        pass


def filterable_inventory():
    """Inventory with an injected provider: Only/Except intent may be saved."""
    from scarecrow.audio_app_inventory import AudioAppInventory

    return AudioAppInventory(lambda: [])


def filterable_owner(tmp_path, owner_type=None):
    """Capture owner whose injected inventory admits saving app filters."""
    from scarecrow.capture_executor import HeadlessCaptureExecutor
    from scarecrow.capture_preferences import CapturePreferencesStore

    return (owner_type or HeadlessCaptureExecutor)(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        app_inventory=filterable_inventory(),
    )


def command(name: str, request_id: str = "r1", **payload: object) -> RuntimeCommand:
    return RuntimeCommand(CommandName(name), request_id, payload)


class _RecordingFactory:
    """Recorder/system-capture factory that records each ``output_path``."""

    def __init__(self) -> None:
        self.paths: list[object] = []
        self.kwargs: list[dict[str, object]] = []
        self.made: list[_HeadlessResource] = []
        self.raise_on_call: int | None = None

    def __call__(self, **kwargs: object) -> _HeadlessResource:
        self.paths.append(kwargs.get("output_path"))
        self.kwargs.append(dict(kwargs))
        if self.raise_on_call == len(self.paths):
            raise RuntimeError("replacement device unavailable")
        resource = _HeadlessResource()
        self.made.append(resource)
        return resource


class _RotationFixture(NamedTuple):
    """The real owner/coordinator pair wired for timed segment rotation."""

    cfg: object
    session: _HeadlessSession
    owner: ScarecrowHeadlessCaptureOwner
    runtime: RuntimeCoordinator
    events: list
    batch: _RotatingHeadlessBatch
    mic_factory: _RecordingFactory
    sys_factory: _RecordingFactory


def _rotating_owner(tmp_path, **overrides) -> _RotationFixture:
    """Build a real headless owner whose segment boundary lands at 30 s."""
    from scarecrow.config import Config

    cfg = Config()
    cfg.SEGMENT_DURATION_SECONDS = 30
    session = _HeadlessSession(tmp_path)
    mic_factory = _RecordingFactory()
    sys_factory = _RecordingFactory()
    batch = _RotatingHeadlessBatch()
    events: list = []
    owner = ScarecrowHeadlessCaptureOwner(
        cfg=cfg,
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        sys_audio=True,
        session_factory=lambda **_kwargs: session,
        recorder_factory=mic_factory,
        sys_capture_factory=sys_factory,
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: batch,
        **overrides,
    )
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)
    return _RotationFixture(
        cfg, session, owner, runtime, events, batch, mic_factory, sys_factory
    )


# Each bucket's amplitude is an int16 PLATEAU (constant value across many
# samples), which survives the real pipeline's int16 -> float32 /32768
# normalize and 48kHz -> 16kHz linear-interpolation resample essentially
# exactly for any interior sample away from a transition edge -- so peak
# magnitude is a robust, source-independent signature to bucket on. The mean
# is NOT used: the trailing silence every burst injects to trip the VAD
# silence boundary dilutes it.
_MIC_AMPLITUDE = 8000  # int16 -> peak ~0.244
_SYS_AMPLITUDE = 16000  # int16 -> peak ~0.488
_HALLUCINATION_AMPLITUDE = 24000  # int16 -> peak ~0.732
_PEAK_TOLERANCE = 0.03  # buckets are ~0.24 apart -- generous margin

_MIC_TEXT = "mira check one two"
_SYS_TEXT = "system playback marker"
_HALLUCINATION_TEXT = "you"  # real Transcriber._HALLUCINATION_BLACKLIST entry

_STT_BUCKETS: list[tuple[int, str]] = [
    (_MIC_AMPLITUDE, _MIC_TEXT),
    (_SYS_AMPLITUDE, _SYS_TEXT),
    (_HALLUCINATION_AMPLITUDE, _HALLUCINATION_TEXT),
]


def _fake_stt(audio, *, sample_rate=None, model=None, **_params):
    """Fake ``speech_stack.client.stt_pcm`` -- content-keyed, NEVER raises.

    Buckets the INJECTED AUDIO by its peak amplitude. The ``source`` label
    ("mic" vs "sys") comes entirely from PRODUCTION routing in
    ``batching.py``/``transcriber.py`` -- this function never sees a source
    label and cannot manufacture one. That decoupling is exactly what lets
    ``test_mic_and_sys_labeled_independently`` catch a real mislabel: a
    call-counter-keyed fake would return text based on submission ORDER
    (poll_drain always drains sys before mic), which happens to match the
    real ordering and would false-green a swapped-label bug instead of
    catching it.
    """
    if audio is None or len(audio) == 0:
        return {"text": ""}
    peak = float(np.max(np.abs(audio)))
    for amplitude, text in _STT_BUCKETS:
        if abs(peak - amplitude / 32768.0) < _PEAK_TOLERANCE:
            return {"text": text}
    return {"text": ""}
