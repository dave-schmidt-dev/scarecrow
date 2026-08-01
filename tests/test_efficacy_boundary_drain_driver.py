"""Unit tests for the source-agnostic boundary-path event driver (Task A0.6).

Hermetic: no daemon, no STT model load, no CoreAudio -- ``_FakeTranscriber``
(in ``scripts/efficacy_hallucination_corpus.py``) stands in for
``scarecrow.transcriber.Transcriber`` and is never actually invoked through
either interception layer (see its docstring).

Covers the task gate directly:
  * Each of the four non-poll drain/flush call sites
    (``pause``/``boundary_unconditional``/``boundary_checked``/
    ``flush_final``) actually lands a submission in the capture list when
    injected mid-clip via ``_replay_clip_with_injected_drain``.
  * A0.1's recall oracle (``ClipResult.speech_preserved``) runs against this
    driver's captured submissions.
  * ``flush_final``'s ``executor.submit`` path specifically: a coordinator
    built with ONLY ``_install_submit_capture`` (the narrower
    ``_build_gated_coordinator``) MISSES it entirely, proving
    ``_install_flush_final_capture`` (the ``_build_full_gated_coordinator``
    superset) is not redundant with the ``self.submit()`` interception.
  * Source-agnosticism: the driver captures submissions from a sys-like
    duck-typed source (``tests.helpers._mock_sys_capture()``, NOT
    ``CorpusReplayMic``) through both the ``self.submit()`` route (a
    ``pause`` injection) and the ``executor.submit`` route (a
    ``flush_final`` injection) -- proving ``_replay_clip_with_injected_drain``
    and its dispatch table never inspect the concrete type of the objects
    they're handed, per B3.1's future sys-harness dependency on this driver.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

# Mirror the import mechanism from tests/test_efficacy_speech_preservation.py /
# tests/test_corpus_replay_seam.py.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from corpus_replay import CorpusReplayMic  # noqa: E402
from efficacy_hallucination_corpus import (  # noqa: E402
    EXPECTED_SPEECH,
    BufferResult,
    ClipResult,
    _build_full_gated_coordinator,
    _build_gated_coordinator,
    _replay_clip_with_injected_drain,
)

from scarecrow.aec_capture import APM_SAMPLE_RATE, FRAME_SAMPLES  # noqa: E402
from scarecrow.config import Config  # noqa: E402
from tests.helpers import _mock_sys_capture  # noqa: E402


def _loud_clip(
    seconds: float, *, amplitude: float = 0.5, freq_hz: float = 440.0
) -> np.ndarray:
    """A continuous (no-silence-boundary) sine wave, RMS well above
    ``Config.VAD_SILENCE_THRESHOLD``/``SYS_VAD_SILENCE_THRESHOLD``.

    Deliberately has NO trailing silence (unlike
    ``test_efficacy_speech_preservation.py``'s ``_speech_then_silence``):
    the four non-poll drain/flush call sites this module tests all
    hard-drain the mic buffer UNCONDITIONALLY on their force-flush stage
    (no speech-ratio gate on mic -- see ``_boundary_drain_unconditional``/
    ``_boundary_drain_checked``/``pause_drain`` stage 2/``flush_final`` in
    ``scarecrow/batching.py``), so a clip that never reaches a silence
    boundary isolates the force-flush path being tested from
    ``_soft_drain_mic``'s own silence-boundary drain, which would otherwise
    also be capable of producing a submission and muddy which code path
    actually captured it. Length is an exact multiple of ``FRAME_SAMPLES``
    so ``CorpusReplayMic``'s frame-splitting drops nothing.
    """
    n = int(seconds * APM_SAMPLE_RATE)
    n -= n % FRAME_SAMPLES
    t = np.arange(n, dtype=np.float64) / APM_SAMPLE_RATE
    return (amplitude * np.sin(2 * np.pi * freq_hz * t)).astype(np.float32)


# ---------------------------------------------------------------------------
# Each of the four non-poll drain kinds lands a mic submission when injected.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "inject_kind",
    ["pause", "boundary_unconditional", "boundary_checked", "flush_final"],
)
def test_injected_drain_kind_lands_a_mic_submission(inject_kind: str) -> None:
    """Asserts an EXACT submission count, not just "any truthy list".

    ``_replay_clip_with_injected_drain``'s own end-of-clip tail catch-all
    (``mic.drain_buffer()`` + ``merge_low_floor_pending`` +
    ``coordinator.submit("mic", ...)``) always fires and always finds
    non-empty residual audio for this fixture (ticks 3-4 of a 4-tick,
    0.5s clip keep accumulating after a tick-2 injection drains the
    buffer). A bare ``assert submissions.get("mic")`` would therefore
    pass even if the injected call site silently failed to submit
    anything -- the tail alone supplies one submission regardless. With
    ``inject_after_ticks=2`` on this fixture there are exactly two
    mic-buffer-touching events that can produce a submission (the
    injection itself, then the tail), so a working injection must yield
    exactly 2 submissions and a no-op injection must yield exactly 1.
    Verified empirically for each of the four kinds by temporarily
    replacing that kind's ``_DRAIN_DISPATCH`` entry with a no-op and
    confirming the count drops to 1 (this assertion would then go red) --
    proving the ``== 2`` check actually discriminates a working injection
    from a silently-failed one, unlike a bare truthy ``.get("mic")``
    check."""
    cfg = Config()
    audio = _loud_clip(seconds=0.5)

    coordinator, submissions = _build_full_gated_coordinator(cfg)
    _replay_clip_with_injected_drain(
        audio, cfg, coordinator, inject_kind=inject_kind, inject_after_ticks=2
    )

    mic_submissions = submissions.get("mic", [])
    assert len(mic_submissions) == 2, (
        f"injecting {inject_kind!r} mid-clip produced "
        f"{len(mic_submissions)} mic submission(s), expected exactly 2 "
        "(one from the injected drain itself, one from the driver's "
        "always-on end-of-clip tail catch-all) -- if this is 1, the "
        "injected call site silently failed to hard-drain/submit and "
        "only the unrelated tail flush produced a submission"
    )


def test_recall_oracle_runs_against_the_injected_drain_driver() -> None:
    """A0.1's recall oracle (``ClipResult.speech_preserved``) must be able to
    read this driver's captured submissions, not just
    ``_replay_clip_through_gate``'s."""
    cfg = Config()
    audio = _loud_clip(seconds=0.5)

    coordinator, submissions = _build_full_gated_coordinator(cfg)
    _replay_clip_with_injected_drain(
        audio,
        cfg,
        coordinator,
        inject_kind="boundary_unconditional",
        inject_after_ticks=2,
    )

    mic_submissions = submissions.get("mic", [])
    assert mic_submissions, "fixture must produce at least one mic submission"

    clip = ClipResult(
        filename="synthetic.wav", label=EXPECTED_SPEECH, duration_seconds=0.0
    )
    for i, buf_audio in enumerate(mic_submissions):
        clip.buffers.append(
            BufferResult(
                index=i, duration_seconds=len(buf_audio) / cfg.SAMPLE_RATE, text=""
            )
        )
    assert clip.speech_preserved is True


# ---------------------------------------------------------------------------
# flush_final's executor.submit path: submit()-only interception misses it.
# ---------------------------------------------------------------------------


def test_submit_only_capture_misses_flush_final() -> None:
    """The narrower ``_build_gated_coordinator`` (``_install_submit_capture``
    only) must NOT observe a ``flush_final`` submission -- it bypasses
    ``coordinator.submit()`` entirely and goes straight to
    ``executor.submit()``. This is the exact gap
    ``_install_flush_final_capture`` exists to close (see the next test)."""
    cfg = Config()
    audio = _loud_clip(seconds=0.3)

    coordinator, mic_submissions = _build_gated_coordinator(cfg)
    mic = CorpusReplayMic(audio, cfg=cfg)
    while mic.feed_next_interval():
        pass  # accumulate audio without draining

    try:
        coordinator.flush_final(mic, None, include_ui=False)
    finally:
        if coordinator._executor is not None:
            coordinator._executor.shutdown(wait=True)

    assert mic_submissions == [], (
        "submit()-only interception unexpectedly observed a flush_final "
        "submission -- if this fails, flush_final no longer bypasses "
        "self.submit(), and _install_flush_final_capture may be dead code"
    )


def test_full_capture_observes_flush_final_via_ensure_executor_patch() -> None:
    """The superset ``_build_full_gated_coordinator`` (adds
    ``_install_flush_final_capture``) DOES observe the same scenario the
    previous test proved submit()-only capture misses."""
    cfg = Config()
    audio = _loud_clip(seconds=0.3)

    coordinator, submissions = _build_full_gated_coordinator(cfg)
    mic = CorpusReplayMic(audio, cfg=cfg)
    while mic.feed_next_interval():
        pass  # accumulate audio without draining

    coordinator.flush_final(mic, None, include_ui=False)

    assert submissions.get("mic"), (
        "flush_final's executor.submit path was not captured -- "
        "_install_flush_final_capture regressed"
    )


# ---------------------------------------------------------------------------
# Source-agnosticism: a sys-like duck-typed source, not just CorpusReplayMic.
# ---------------------------------------------------------------------------


def test_source_agnostic_driver_captures_sys_via_self_submit_route() -> None:
    """``pause`` routes its force-flush sys submission through
    ``coordinator.submit()`` (the ``_install_submit_capture`` layer) --
    proving the driver captures a non-``CorpusReplayMic`` duck-typed source
    through that route."""
    cfg = Config()
    audio = _loud_clip(seconds=0.5)

    coordinator, submissions = _build_full_gated_coordinator(cfg)
    mock_sys = _mock_sys_capture()
    sys_audio = np.full(4000, 0.5, dtype=np.float32)
    # Empty chunk_energies bypasses the sys speech-ratio gate entirely (see
    # _sys_gate_helper's "no gate data" no-op convention), keeping this test
    # focused on capture plumbing rather than VAD gate tuning.
    mock_sys.drain_buffer_with_energies.return_value = (sys_audio, [])

    _replay_clip_with_injected_drain(
        audio,
        cfg,
        coordinator,
        inject_kind="pause",
        inject_after_ticks=2,
        sys_cap=mock_sys,
    )

    assert submissions.get("sys"), (
        "pause injection with a sys-like duck-typed source produced no sys "
        "submission via the self.submit() route"
    )
    assert len(submissions["sys"][0]) == len(sys_audio)


def test_source_agnostic_driver_captures_sys_via_executor_route() -> None:
    """``flush_final`` routes its sys submission through
    ``executor.submit()`` (the ``_install_flush_final_capture`` layer) --
    proving the driver captures a non-``CorpusReplayMic`` duck-typed source
    through THAT route too, not just the self.submit() one above."""
    cfg = Config()
    audio = _loud_clip(seconds=0.5)

    coordinator, submissions = _build_full_gated_coordinator(cfg)
    mock_sys = _mock_sys_capture()
    sys_audio = np.full(4000, 0.5, dtype=np.float32)
    mock_sys.drain_buffer.return_value = sys_audio

    _replay_clip_with_injected_drain(
        audio,
        cfg,
        coordinator,
        inject_kind="flush_final",
        inject_after_ticks=2,
        sys_cap=mock_sys,
    )

    assert submissions.get("sys"), (
        "flush_final injection with a sys-like duck-typed source produced "
        "no sys submission via the executor.submit() route"
    )
    assert len(submissions["sys"][0]) == len(sys_audio)


# ---------------------------------------------------------------------------
# Driver input validation.
# ---------------------------------------------------------------------------


def test_replay_rejects_poll_and_unknown_inject_kinds() -> None:
    cfg = Config()
    audio = _loud_clip(seconds=0.3)
    coordinator, _ = _build_full_gated_coordinator(cfg)

    with pytest.raises(ValueError):
        _replay_clip_with_injected_drain(
            audio, cfg, coordinator, inject_kind="poll", inject_after_ticks=1
        )
    with pytest.raises(ValueError):
        _replay_clip_with_injected_drain(
            audio, cfg, coordinator, inject_kind="bogus", inject_after_ticks=1
        )
