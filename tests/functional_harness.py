"""Hermetic reusable functional-test harness.

Houses shared helpers, mock/fake factories, audio injection utilities, event
waiters, and log capture handlers for hermetic app functional tests.
"""

from __future__ import annotations

import contextlib
import logging
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from scarecrow.app import ScarecrowApp
from scarecrow.recorder import AudioRecorder as _RealAudioRecorder
from scarecrow.sys_audio import SystemAudioCapture as _RealSystemAudioCapture
from scarecrow.transcriber import Transcriber
from tests.helpers import _read_jsonl

# ---------------------------------------------------------------------------
# Log capture handler
# ---------------------------------------------------------------------------


class _LogCapture(logging.Handler):
    """Captures scarecrow.* log records so cycles can report which recovery
    path the app's own watchdog actually took (plain restart vs. the
    heavier device-topology rebuild) — see module docstring."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.records: list[tuple[float, str, str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(
            (time.monotonic(), record.levelname, record.name, record.getMessage())
        )

    def since(self, t0: float) -> list[tuple[float, str, str, str]]:
        return [r for r in self.records if r[0] >= t0]


# ---------------------------------------------------------------------------
# fake_stt -- content-keyed, NEVER call-counter-keyed (see module docstring
# on the mic/sys mislabel hazard this must catch)
# ---------------------------------------------------------------------------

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

_MIC_TEXT = "mike check one two"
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


# ---------------------------------------------------------------------------
# Real-but-neutered recorder/capture factories (Task 1.1)
# ---------------------------------------------------------------------------


def _real_recorder_factory(*args, **kwargs):
    """``@patch(...AudioRecorder)`` side_effect, shared by both patch sites
    (``scarecrow.app.AudioRecorder`` and ``scarecrow.capture.AudioRecorder``
    -- see ``_functional_app``'s docstring on why both are patched).

    Constructs a REAL ``AudioRecorder`` so its ``_callback``/energy/VAD/
    ``ChunkBuffer`` all run for real (calling ``._callback()`` directly is
    an established pattern -- ``tests/test_recorder.py:194``). ``.start()``/
    ``.stop()``/``.restart_stream()`` are all stubbed so no real
    ``sounddevice.InputStream`` ever opens. ``.start()`` would normally flip
    ``_recording`` True before ``_callback_inner`` will buffer anything --
    since the stub is a no-op, flip it here instead.

    ``restart_stream`` stub (testing-harness D.1/D.2): a real ``_tick()``
    firing under thread contention (e.g. during segment rotation's
    ``@work(thread=True)`` worker) calls ``_check_device_loss()``, which
    grades this recorder's warm-up clock as "never warmed up" (``.start()``
    never stamps ``_start_monotonic`` since it's a no-op) and calls
    ``recorder.restart_stream()``. Left unstubbed, that opens a REAL,
    never-torn-down ``sd.InputStream`` -- confirmed empirically (D.1 spike)
    to cause escalating latency and an eventual SIGSEGV. Stubbing it here,
    mirroring the ``.start``/``.stop`` pattern, closes that hole regardless
    of which timer race exposes it.
    """
    rec = _RealAudioRecorder(*args, **kwargs)
    rec.start = MagicMock(name="AudioRecorder.start (stub)")
    rec.stop = MagicMock(
        name="AudioRecorder.stop (stub)", return_value=rec._output_path
    )
    rec.restart_stream = MagicMock(name="AudioRecorder.restart_stream (stub)")
    rec._recording = True
    return rec


_FAKE_SYS_DEVICE_INFO = {
    "default_samplerate": 48000.0,
    "max_input_channels": 2,
    "name": "Fake System Tap",
}


def _real_sys_capture_factory(*args, **kwargs):
    """``@patch("scarecrow.sys_audio.SystemAudioCapture")`` side_effect.

    Mirrors ``_real_recorder_factory`` for the standalone sys-tap capture.
    Real construction calls ``sd.query_devices(device)`` -- the caller must
    also patch ``sounddevice.query_devices`` (see ``_FAKE_SYS_DEVICE_INFO``)
    so this never touches real hardware.
    """
    cap = _RealSystemAudioCapture(*args, **kwargs)
    cap.start = MagicMock(name="SystemAudioCapture.start (stub)")
    cap.stop = MagicMock(
        name="SystemAudioCapture.stop (stub)", return_value=cap._output_path
    )
    cap._recording = True
    return cap


@contextlib.asynccontextmanager
async def _functional_app(*, sys_audio: bool = False):
    """Yield ``(app, pilot)`` for a real-pipeline, hermetic functional test.

    Hard contract (Task 1.1):
      - a REAL ``Transcriber`` (never ``tests.helpers._mock_transcriber``) so
        ``transcribe_batch`` genuinely reaches the patched ``client.stt_pcm``
        seam, including the real hallucination filter and retry/circuit-
        breaker logic;
      - ``app._preflight_check`` bypassed (test env has no real device
        topology to query);
      - a REAL, neutered ``AudioRecorder`` (and, when ``sys_audio``, a REAL
        neutered ``SystemAudioCapture``) so ``_callback``/VAD/
        ``ChunkBuffer`` all run for real -- only ``.start()``/``.stop()``/
        ``.restart_stream()`` are stubbed.

    Deliberately does NOT touch ``app._aec_enabled`` or install a live AEC
    mock: the autouse ``_neutralize_aec`` fixture (``tests/conftest.py``)
    already keeps AEC inert for every test in the suite, so
    ``_stt_mic_source()`` always falls back to the raw recorder here (see
    ``test_aec_dead_routes_to_raw_and_transcribes``).

    Patches ``AudioRecorder`` at BOTH its ``scarecrow.app`` import site (the
    initial recorder, constructed in ``ScarecrowApp.__init__``) AND its
    ``scarecrow.capture`` import site (testing-harness D.2): segment
    rotation rebuilds the recorder through
    ``capture.build_recorders_for_segment``, which constructs
    ``AudioRecorder`` via ``scarecrow/capture.py``'s own module-level import,
    not app.py's -- patching only the app.py site would leave a rotated-in
    recorder real and unstubbed, opening a genuine ``sd.InputStream`` the
    moment rotation's off-loop worker calls its real ``.start()``.

    Pauses ``_tick_timer`` (and ``_batch_timer``, the VAD-poll interval)
    right after mount. ``_tick_timer`` drives ``_check_device_loss()``,
    which grades the mic recorder's ``_start_monotonic`` warm-up clock --
    never stamped here since ``.start()`` is stubbed -- so a real tick would
    treat the recorder as perpetually "never warmed up" and call
    ``restart_stream()`` the moment 10s of wall-clock elapses. That alone
    doesn't break hermeticity anymore -- ``_real_recorder_factory`` stubs
    ``restart_stream`` too (testing-harness D.1/D.2: a real ``_tick()`` can
    still slip through under thread contention despite this pause/resume
    sequencing being a race, not a guarantee -- see the stub's own
    docstring) -- but draining is still driven exclusively through the hard
    contract's ``app._on_vad_poll()`` call, so ``_batch_timer`` firing on
    its own would only be redundant background noise.
    """
    transcriber = Transcriber()
    transcriber.prepare()

    patches = [
        patch("scarecrow.transcriber.client.stt_pcm", side_effect=_fake_stt),
        patch("scarecrow.app.AudioRecorder", side_effect=_real_recorder_factory),
        patch("scarecrow.capture.AudioRecorder", side_effect=_real_recorder_factory),
    ]
    tap_handle = None
    if sys_audio:
        tap_handle = MagicMock(device_index=3, tap_id=1, aggregate_id=2)
        patches.append(
            patch(
                "scarecrow.sys_audio.SystemAudioCapture",
                side_effect=_real_sys_capture_factory,
            )
        )
        patches.append(
            patch(
                "sounddevice.query_devices",
                return_value=dict(_FAKE_SYS_DEVICE_INFO),
            )
        )

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)

        app = ScarecrowApp(
            transcriber=transcriber, sys_audio=sys_audio, tap_handle=tap_handle
        )
        app._preflight_check = lambda: True  # type: ignore[method-assign]

        async with app.run_test() as pilot:
            await pilot.pause()
            if app._tick_timer is not None:
                app._tick_timer.pause()
            if app._batch_timer is not None:
                app._batch_timer.pause()
            yield app, pilot


# ---------------------------------------------------------------------------
# Audio injection helpers -- drive the REAL callbacks directly
# ---------------------------------------------------------------------------

_CHUNK_MS = 100


def _inject_mic_burst(
    app: ScarecrowApp,
    *,
    amplitude: int,
    loud_chunks: int = 5,
    silent_chunks: int = 13,
) -> None:
    """Drive the real, neutered ``AudioRecorder``'s PortAudio callback directly.

    ``loud_chunks`` at ``amplitude`` (int16 plateau) followed by
    ``silent_chunks`` of true digital zero -- past
    ``Config.VAD_MIN_SILENCE_MS``'s boundary (1250ms / 100ms chunks = 13
    consecutive silent chunks) so ``drain_to_silence`` finds a genuine
    silence boundary, mirroring a spoken burst followed by quiet.
    ``amplitude=0``/``loud_chunks=0`` degenerates to a pure sub-floor
    injection (see ``test_near_silent_mic_skipped``).
    """
    rec = app._audio_recorder
    assert rec is not None, "AudioRecorder must exist before injecting audio"
    samples_per_chunk = int(app._cfg.RECORDING_SAMPLE_RATE * _CHUNK_MS / 1000)
    for _ in range(loud_chunks):
        indata = np.full((samples_per_chunk, 1), amplitude, dtype=np.int16)
        rec._callback(indata, samples_per_chunk, None, None)
    for _ in range(silent_chunks):
        indata = np.zeros((samples_per_chunk, 1), dtype=np.int16)
        rec._callback(indata, samples_per_chunk, None, None)


def _inject_sys_burst(
    app: ScarecrowApp,
    *,
    amplitude: int,
    loud_chunks: int = 10,
    silent_chunks: int = 13,
) -> None:
    """Drive the real, neutered ``SystemAudioCapture``'s callback directly.

    Uses the capture's ACTUAL ``_channels`` (not hardcoded mono) so the real
    stereo-to-mono downmix in ``_callback_inner`` runs, mirroring a real
    Process Tap. Defaults (10 loud + 13 silent @ 100ms) clear both
    ``SYS_VAD_MIN_BUFFER_SECONDS`` (2.0s) and the silence-boundary scan.
    """
    cap = app._sys_capture
    assert cap is not None, "SystemAudioCapture must exist before injecting audio"
    samples_per_chunk = int(cap._sample_rate * _CHUNK_MS / 1000)
    channels = cap._channels
    for _ in range(loud_chunks):
        indata = np.full((samples_per_chunk, channels), amplitude, dtype=np.int16)
        cap._callback(indata, samples_per_chunk, None, None)
    for _ in range(silent_chunks):
        indata = np.zeros((samples_per_chunk, channels), dtype=np.int16)
        cap._callback(indata, samples_per_chunk, None, None)


# ---------------------------------------------------------------------------
# Reap helper -- poll transcript.jsonl via pilot.pause(), never future.result()
# ---------------------------------------------------------------------------

_POSITIVE_TIMEOUT = 2.0  # plan: "bounded ~2s poll"
_NEGATIVE_TIMEOUT = 1.0  # negative assertions are structural, not timing races
_POLL_STEP = 0.1


def _is_transcript(source: str | None = None):
    """Return a predicate matching a ``type=="transcript"`` event, optionally
    also requiring an exact ``source``."""

    def _match(event: dict) -> bool:
        if event.get("type") != "transcript":
            return False
        return source is None or event.get("source") == source

    return _match


async def _wait_for_event(
    pilot, path: Path, predicate, *, timeout: float
) -> dict | None:
    """Poll ``path`` (a ``transcript.jsonl``) via ``await pilot.pause()`` until
    an event matching ``predicate`` appears, or ``timeout`` elapses.

    ``call_from_thread`` blocks the batch worker until the event loop
    services it, so the transcript append precedes future completion
    (CR-10) -- polling the file via repeated ``pilot.pause()`` calls gives
    the loop that chance without ever blocking on a future directly
    (INV-3). Returns the matching event dict, or ``None`` on timeout.
    """
    deadline = time.monotonic() + timeout
    while True:
        await pilot.pause(delay=_POLL_STEP)
        if path.exists():
            for event in _read_jsonl(path):
                if predicate(event):
                    return event
        if time.monotonic() >= deadline:
            return None
