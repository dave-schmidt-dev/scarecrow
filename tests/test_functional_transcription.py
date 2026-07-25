"""Phase 1 hermetic functional-transcription suite (Tier 1).

Drives the REAL audio -> transcript pipeline headlessly: synthetic PCM is
injected through the actual PortAudio callback
(``AudioRecorder._callback`` / ``SystemAudioCapture._callback``), so the
real VAD/``ChunkBuffer``/hallucination-filter/source-routing logic all run
unmodified. The ONLY thing stubbed is the neural RPC seam,
``speech_stack.client.stt_pcm`` (``scarecrow/transcriber.py:16,106``) --
everything upstream and downstream of that one call is production code.

See ``~/Documents/Projects/.plans/scarecrow/functional-test-suite-2026-07-25.md``
for the full seam table and rationale.

Honest limit: these tests inject frames WE provide, so they validate the
SOFTWARE pipeline only (VAD, batching, hallucination filter, source
routing, mute/pause, transcript schema) -- never hardware failure modes
(bug #25 raw-recorder starvation, Bluetooth-switch AEC flaps). Those live
below this suite's injection seam; a green run here must never be read as
"the AEC/BT hardware bugs are covered." Tier 2 (a separate, hardware-gated,
owner-verified file, NOT part of this suite) targets those.
"""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow.app import AppState, ScarecrowApp
from scarecrow.recorder import AudioRecorder as _RealAudioRecorder
from scarecrow.sys_audio import SystemAudioCapture as _RealSystemAudioCapture
from scarecrow.transcriber import Transcriber
from tests.helpers import _read_jsonl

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
    """``@patch("scarecrow.app.AudioRecorder")`` side_effect.

    Constructs a REAL ``AudioRecorder`` so its ``_callback``/energy/VAD/
    ``ChunkBuffer`` all run for real (calling ``._callback()`` directly is
    an established pattern -- ``tests/test_recorder.py:194``). Only
    ``.start()``/``.stop()`` are stubbed so no real
    ``sounddevice.InputStream`` ever opens. ``.start()`` would normally flip
    ``_recording`` True before ``_callback_inner`` will buffer anything --
    since the stub is a no-op, flip it here instead.
    """
    rec = _RealAudioRecorder(*args, **kwargs)
    rec.start = MagicMock(name="AudioRecorder.start (stub)")
    rec.stop = MagicMock(
        name="AudioRecorder.stop (stub)", return_value=rec._output_path
    )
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
        ``ChunkBuffer`` all run for real -- only ``.start()``/``.stop()``
        are stubbed.

    Deliberately does NOT touch ``app._aec_enabled`` or install a live AEC
    mock: the autouse ``_neutralize_aec`` fixture (``tests/conftest.py``)
    already keeps AEC inert for every test in the suite, so
    ``_stt_mic_source()`` always falls back to the raw recorder here (see
    ``test_aec_dead_routes_to_raw_and_transcribes``).

    Pauses ``_tick_timer`` (and ``_batch_timer``, the VAD-poll interval)
    right after mount. ``_tick_timer`` drives ``_check_device_loss()``,
    which grades the mic recorder's ``_start_monotonic`` warm-up clock --
    never stamped here since ``.start()`` is stubbed -- so a real tick would
    treat the recorder as perpetually "never warmed up" and call its REAL,
    unstubbed ``restart_stream()`` (a genuine ``sd.InputStream`` open) the
    moment 10s of wall-clock elapses, breaking hermeticity. Draining is
    driven exclusively through the hard contract's ``app._on_vad_poll()``
    call anyway, so ``_batch_timer`` firing on its own would only be
    redundant background noise.
    """
    transcriber = Transcriber()
    transcriber.prepare()

    patches = [
        patch("scarecrow.transcriber.client.stt_pcm", side_effect=_fake_stt),
        patch("scarecrow.app.AudioRecorder", side_effect=_real_recorder_factory),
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


# ---------------------------------------------------------------------------
# The 8 hermetic tests (Task 1.2) -- all driven via app._on_vad_poll()
# ---------------------------------------------------------------------------


async def test_mic_audio_produces_mic_transcript() -> None:
    """Loud-then-silent mic PCM through the real VAD produces a mic transcript."""
    async with _functional_app() as (app, pilot):
        assert app.state is AppState.RECORDING
        _inject_mic_burst(app, amplitude=_MIC_AMPLITUDE)
        app._on_vad_poll()

        event = await _wait_for_event(
            pilot,
            app._session.transcript_path,
            _is_transcript("mic"),
            timeout=_POSITIVE_TIMEOUT,
        )

        assert event is not None, "Expected a mic transcript event"
        assert event["text"] == _MIC_TEXT
        assert event["source"] == "mic"


async def test_sys_audio_produces_sys_transcript() -> None:
    """A sys-audio-only burst produces a sys transcript, correctly labeled."""
    async with _functional_app(sys_audio=True) as (app, pilot):
        assert app._sys_capture is not None
        _inject_sys_burst(app, amplitude=_SYS_AMPLITUDE)
        app._on_vad_poll()

        event = await _wait_for_event(
            pilot,
            app._session.transcript_path,
            _is_transcript("sys"),
            timeout=_POSITIVE_TIMEOUT,
        )

        assert event is not None, "Expected a sys transcript event"
        assert event["text"] == _SYS_TEXT
        assert event["source"] == "sys"


async def test_mic_and_sys_labeled_independently() -> None:
    """Mic and sys audio in the same poll land under their own, uncrossed labels.

    Subsumes #1/#2 but kept separate for diagnosability (plan). This is the
    critical anti-false-green test: ``_fake_stt`` is keyed on audio CONTENT
    (peak amplitude), never on call order or a counter, so a mic/sys
    mislabel in production routing surfaces as a mismatched text/source
    pairing here rather than a coincidentally-correct guess (see
    ``_fake_stt``'s docstring).
    """
    async with _functional_app(sys_audio=True) as (app, pilot):
        _inject_sys_burst(app, amplitude=_SYS_AMPLITUDE)
        _inject_mic_burst(app, amplitude=_MIC_AMPLITUDE)
        app._on_vad_poll()

        mic_event = await _wait_for_event(
            pilot,
            app._session.transcript_path,
            _is_transcript("mic"),
            timeout=_POSITIVE_TIMEOUT,
        )
        sys_event = await _wait_for_event(
            pilot,
            app._session.transcript_path,
            _is_transcript("sys"),
            timeout=_POSITIVE_TIMEOUT,
        )

        assert mic_event is not None, "Expected a mic transcript event"
        assert sys_event is not None, "Expected a sys transcript event"
        assert mic_event["text"] == _MIC_TEXT
        assert sys_event["text"] == _SYS_TEXT


async def test_muted_mic_produces_no_transcript() -> None:
    """A muted mic never reaches drain_to_silence -- no mic transcript at all.

    Mute gate: ``batching.py`` ``poll_drain``'s ``if not
    self._bindings.mic_muted(): self._soft_drain_mic(...)`` (~168-171),
    reached only via ``_on_vad_poll``.
    """
    async with _functional_app() as (app, pilot):
        app._mic_muted = True
        _inject_mic_burst(app, amplitude=_MIC_AMPLITUDE)
        app._on_vad_poll()

        event = await _wait_for_event(
            pilot,
            app._session.transcript_path,
            _is_transcript("mic"),
            timeout=_NEGATIVE_TIMEOUT,
        )

        assert event is None, "Muted mic must not produce a transcript"


async def test_paused_recording_produces_no_transcript() -> None:
    """AppState.PAUSED short-circuits _on_vad_poll before any drain runs
    (``app.py:2319``)."""
    async with _functional_app() as (app, pilot):
        app.state = AppState.PAUSED
        _inject_mic_burst(app, amplitude=_MIC_AMPLITUDE)
        app._on_vad_poll()

        event = await _wait_for_event(
            pilot,
            app._session.transcript_path,
            _is_transcript("mic"),
            timeout=_NEGATIVE_TIMEOUT,
        )

        assert event is None, "Paused recording must not produce a transcript"


async def test_hallucination_fragment_filtered() -> None:
    """A daemon response of 'you' is dropped by the real hallucination filter
    (``transcriber.py`` ``_is_hallucination`` / ``_HALLUCINATION_BLACKLIST``,
    ~118-127), never reaching a transcript event."""
    async with _functional_app() as (app, pilot):
        _inject_mic_burst(app, amplitude=_HALLUCINATION_AMPLITUDE)
        app._on_vad_poll()

        event = await _wait_for_event(
            pilot,
            app._session.transcript_path,
            _is_transcript(),
            timeout=_NEGATIVE_TIMEOUT,
        )

        assert event is None, "Hallucinated 'you' must be filtered, not transcribed"


async def test_near_silent_mic_skipped() -> None:
    """Sub-floor-energy mic audio never clears the speech-ratio gate
    (``batching.py`` ``_soft_drain_mic``'s primary/low-floor ratio checks;
    ref ``test_app_vad_events.py::test_vad_skips_near_silent_mic_audio``).

    Asserts on ``app._batch.submit`` call count directly, not just
    transcript-absence: zero-amplitude audio's ``_fake_stt`` response is
    already empty text on its own (it matches no bucket), so a
    transcript-absence-only check would still pass even if the speech-ratio
    gate were deleted and the audio were submitted anyway. Spying on
    ``submit`` is what actually discriminates "gate skipped it" from "STT
    returned nothing" (mirrors ``test_app_vad_events.py``'s
    ``len(submit_calls) == 0`` reference assertion).
    """
    async with _functional_app() as (app, pilot):
        submit_calls: list[str] = []
        original_submit = app._batch.submit

        def _spy_submit(source, audio, elapsed):
            submit_calls.append(source)
            return original_submit(source, audio, elapsed)

        app._batch.submit = _spy_submit  # type: ignore[method-assign]

        _inject_mic_burst(app, amplitude=0, loud_chunks=0, silent_chunks=20)
        app._on_vad_poll()

        assert submit_calls == [], (
            "Near-silent audio must not be submitted for STT "
            f"(speech-ratio gate did not fire; submit() called with {submit_calls!r})"
        )

        event = await _wait_for_event(
            pilot,
            app._session.transcript_path,
            _is_transcript(),
            timeout=_NEGATIVE_TIMEOUT,
        )

        assert event is None, "Near-silent audio must not be submitted for STT"


async def test_aec_dead_routes_to_raw_and_transcribes() -> None:
    """With AEC inert (autouse ``_neutralize_aec``), ``_stt_mic_source()``
    resolves to the raw recorder -- and mic audio drained through THAT
    routing still transcribes. Tests routing (CR-3), not bug #25's
    raw-recorder starvation."""
    async with _functional_app() as (app, pilot):
        assert app._stt_mic_source() is app._audio_recorder

        _inject_mic_burst(app, amplitude=_MIC_AMPLITUDE)
        app._on_vad_poll()

        event = await _wait_for_event(
            pilot,
            app._session.transcript_path,
            _is_transcript("mic"),
            timeout=_POSITIVE_TIMEOUT,
        )

        assert event is not None, "Expected a mic transcript event"
        assert event["text"] == _MIC_TEXT


# ---------------------------------------------------------------------------
# Task 1.3: opt-in real-STT accuracy test (guarded, direct-pytest only)
# ---------------------------------------------------------------------------

_STT_FIXTURE = os.environ.get("SCARECROW_STT_FIXTURE")


def _daemon_reachable() -> bool:
    """Reachability check named in Task 1.3: a real ``client.status()`` ping.

    Only ever called when ``_STT_FIXTURE`` is truthy (see the ``and``
    short-circuit below) -- the gate's ``env -i`` strips
    ``SCARECROW_STT_FIXTURE``, so this never attempts a daemon connection
    during ``bash scripts/run_test_suite.sh``.
    """
    try:
        from speech_stack import client

        client.status(timeout=2.0)
        return True
    except Exception:
        return False


def _word_error_rate(reference: str, hypothesis: str) -> float:
    """Standard word-level Levenshtein WER, loose accuracy check only."""
    ref_words = reference.split()
    hyp_words = hypothesis.split()
    if not ref_words:
        return 0.0 if not hyp_words else 1.0

    prev_row = list(range(len(hyp_words) + 1))
    for i, ref_word in enumerate(ref_words, start=1):
        curr_row = [i] + [0] * len(hyp_words)
        for j, hyp_word in enumerate(hyp_words, start=1):
            cost = 0 if ref_word == hyp_word else 1
            curr_row[j] = min(
                prev_row[j] + 1,  # deletion
                curr_row[j - 1] + 1,  # insertion
                prev_row[j - 1] + cost,  # substitution
            )
        prev_row = curr_row
    return prev_row[-1] / len(ref_words)


@pytest.mark.skipif(
    not _STT_FIXTURE,
    reason=(
        "Opt-in: set SCARECROW_STT_FIXTURE=/path/to/clip.wav (+ a sidecar "
        "clip.txt reference transcript) to run. "
        "scripts/run_test_suite.sh runs under `env -i`, which strips this "
        "var, so this test always skips in the gate by design (CR-5) -- run "
        "directly: SCARECROW_STT_FIXTURE=... uv run pytest -k real_stt_accuracy"
    ),
)
@pytest.mark.skipif(
    bool(_STT_FIXTURE) and not _daemon_reachable(),
    reason="speech daemon unreachable (speech_stack.client.status())",
)
def test_real_stt_accuracy() -> None:
    """Real-daemon accuracy smoke test against an owner-supplied clip.

    Format (CR-1: no audio committed): ``SCARECROW_STT_FIXTURE`` points at a
    WAV file; the reference transcript lives in a sidecar text file with the
    same stem and a ``.txt`` extension (e.g. ``clip.wav`` + ``clip.txt``).
    Point this at a public-domain clip on your own machine -- nothing here
    reads from or writes to the repository.
    """
    import wave

    from speech_stack import client

    from scarecrow.audio_util import finalize_audio
    from scarecrow.config import config as cfg

    wav_path = Path(_STT_FIXTURE)
    text_path = wav_path.with_suffix(".txt")
    assert wav_path.exists(), f"SCARECROW_STT_FIXTURE WAV not found: {wav_path}"
    assert text_path.exists(), f"Reference text sidecar not found: {text_path}"
    reference = text_path.read_text(encoding="utf-8").strip().lower()

    with wave.open(str(wav_path), "rb") as wf:
        native_rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    audio_i16 = np.frombuffer(raw, dtype=np.int16).reshape(-1, 1)
    audio = finalize_audio(
        [audio_i16], native_rate, cfg.SAMPLE_RATE, input_format="int16"
    )

    result = client.stt_pcm(
        audio, sample_rate=cfg.SAMPLE_RATE, model=cfg.PARAKEET_MODEL
    )
    hypothesis = result["text"].strip().lower()

    wer = _word_error_rate(reference, hypothesis)
    assert wer < 0.5, (
        f"WER {wer:.2f} too high -- hypothesis={hypothesis!r} reference={reference!r}"
    )
