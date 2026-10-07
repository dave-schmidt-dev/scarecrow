"""Hermetic native functional-transcription suite.

Synthetic PCM traverses the actual raw-recorder callback and aggregate
far-channel ingestion. The native owner, recorder/system writer lifecycle,
AEC routing, batching, VAD/ChunkBuffer and transcript persistence are production
code. Only hardware InputStreams/aggregate handles, APM DSP and the neural RPC
(`speech_stack.client.stt_pcm`) are synthetic.

These eight cases qualify software text/source routing, mute/pause admission,
hallucination filtering, near-silence submission gating and raw-mic fallback.
They do not qualify physical audio hardware, Bluetooth/AEC behavior or real
model accuracy. The separate opt-in accuracy test remains unchanged.
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pytest

from tests._native_runtime_support import (
    _HALLUCINATION_AMPLITUDE,
    _MIC_AMPLITUDE,
    _MIC_TEXT,
    _SYS_AMPLITUDE,
    _SYS_TEXT,
)
from tests.native_pipeline_harness import (
    inject_mic_burst,
    inject_sys_burst,
    is_transcript,
    native_pipeline,
    wait_for_event,
)

_POSITIVE_TIMEOUT = 2.0
_NEGATIVE_TIMEOUT = 1.0

# ---------------------------------------------------------------------------
# The 8 hermetic tests (Task 1.2) -- all driven via HeadlessCaptureExecutor.poll()
# ---------------------------------------------------------------------------


async def test_mic_audio_produces_mic_transcript() -> None:
    """Loud-then-silent mic PCM through the real VAD produces a mic transcript."""
    async with native_pipeline() as owner:
        assert owner.resource_view.mic is not None
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        owner.poll()

        event = await wait_for_event(
            owner,
            is_transcript("mic"),
            timeout=_POSITIVE_TIMEOUT,
        )

        assert event is not None, "Expected a mic transcript event"
        assert event["text"] == _MIC_TEXT
        assert event["source"] == "mic"


async def test_sys_audio_produces_sys_transcript() -> None:
    """A sys-audio-only burst produces a sys transcript, correctly labeled."""
    async with native_pipeline(sys_audio=True) as owner:
        assert owner.resource_view.system is not None
        inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE)
        owner.poll()

        event = await wait_for_event(
            owner,
            is_transcript("sys"),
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
    async with native_pipeline(sys_audio=True) as owner:
        inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE)
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        owner.poll()

        mic_event = await wait_for_event(
            owner,
            is_transcript("mic"),
            timeout=_POSITIVE_TIMEOUT,
        )
        sys_event = await wait_for_event(
            owner,
            is_transcript("sys"),
            timeout=_POSITIVE_TIMEOUT,
        )

        assert mic_event is not None, "Expected a mic transcript event"
        assert sys_event is not None, "Expected a sys transcript event"
        assert mic_event["text"] == _MIC_TEXT
        assert sys_event["text"] == _SYS_TEXT


async def test_muted_mic_produces_no_transcript() -> None:
    """Native mute rejects in-flight raw PCM and excludes mic batch polling."""
    async with native_pipeline() as owner:
        owner.set_muted("mic", True)
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        owner.poll()

        event = await wait_for_event(
            owner,
            is_transcript("mic"),
            timeout=_NEGATIVE_TIMEOUT,
        )

        assert event is None, "Muted mic must not produce a transcript"


async def test_paused_recording_produces_no_transcript() -> None:
    """Native pause fences polling and stops admission of new mic PCM."""
    async with native_pipeline() as owner:
        owner.pause()
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        owner.poll()

        event = await wait_for_event(
            owner,
            is_transcript("mic"),
            timeout=_NEGATIVE_TIMEOUT,
        )

        assert event is None, "Paused recording must not produce a transcript"


async def test_hallucination_fragment_filtered() -> None:
    """The production transcriber blacklist drops 'you' before persistence."""
    async with native_pipeline() as owner:
        inject_mic_burst(owner, amplitude=_HALLUCINATION_AMPLITUDE)
        owner.poll()

        event = await wait_for_event(
            owner,
            is_transcript(),
            timeout=_NEGATIVE_TIMEOUT,
        )

        assert event is None, "Hallucinated 'you' must be filtered, not transcribed"


async def test_near_silent_mic_skipped() -> None:
    """Sub-floor-energy mic audio never clears the speech-ratio gate
    (``batch_policy`` primary/low-floor ratio checks;
    ref ``test_app_vad_events.py::test_vad_skips_near_silent_mic_audio``).

    Asserts on the batch core submission seam call count directly, not just
    transcript-absence: zero-amplitude audio's ``_fake_stt`` response is
    already empty text on its own (it matches no bucket), so a
    transcript-absence-only check would still pass even if the speech-ratio
    gate were deleted and the audio were submitted anyway. Spying on
    the core ``_submit`` is what actually discriminates "gate skipped it" from "STT
    returned nothing" (mirrors ``test_app_vad_events.py``'s
    ``len(submit_calls) == 0`` reference assertion).
    """
    async with native_pipeline() as owner:
        submit_calls: list[str] = []
        original_submit = owner._batch._impl._submit

        def _spy_submit(source, audio, elapsed, span_map=None):
            submit_calls.append(source)
            return original_submit(source, audio, elapsed, span_map)

        owner._batch._impl._submit = _spy_submit  # type: ignore[method-assign]

        inject_mic_burst(owner, amplitude=0, loud_chunks=0, silent_chunks=20)
        owner.poll()

        assert submit_calls == [], (
            "Near-silent audio must not be submitted for STT "
            f"(speech-ratio gate did not fire; submit() called with {submit_calls!r})"
        )

        event = await wait_for_event(
            owner,
            is_transcript(),
            timeout=_NEGATIVE_TIMEOUT,
        )

        assert event is None, "Near-silent audio must not be submitted for STT"


async def test_aec_dead_routes_to_raw_and_transcribes() -> None:
    """With the aggregate unavailable, actual AEC start leaves the owner
    routing to the raw recorder -- and mic audio drained through THAT
    routing still transcribes. Tests routing (CR-3), not bug #25's
    raw-recorder starvation."""
    async with native_pipeline() as owner:
        assert owner._stt_source() is owner.resource_view.mic

        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        owner.poll()

        event = await wait_for_event(
            owner,
            is_transcript("mic"),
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
