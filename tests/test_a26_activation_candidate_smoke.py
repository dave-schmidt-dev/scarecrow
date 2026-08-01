"""A2.6 — hermetic smoke test for the exact candidate env-var combination.

Originally BUILD-ONLY (Cluster 2 plan, Task A2.6): this file did not change
any ``Config`` default and did not touch ``scarecrow/batching.py`` — it
pre-verified, hermetically, the exact one-line env-var override ahead of
the owner's manual verification procedure (see
``scripts/fixtures/aec-corpus/A2.6-activation-readiness.md``). The owner
ran that manual test on 2026-08-01 and confirmed the mic-side result;
``Config``'s shipped defaults were then flipped to these candidate values.
This file still exercises the real env-var parsing path (as opposed to
``Config(...)`` dataclass kwargs elsewhere), which remains useful coverage
independent of activation state:

    SCARECROW_VAD_LOW_FLOOR_STREAK=4 SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR=0.002 <launch>

Individually, both env vars already have coverage (``tests/test_config.py``
for ``SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR``, ``tests/
test_efficacy_vad_streak_variation.py`` for ``SCARECROW_VAD_LOW_FLOOR_STREAK``)
and the gate's suppression behavior already has extensive coverage in
``tests/test_batching.py`` (A1.3/A1.6/A1.7) via ``Config(...)`` dataclass
kwargs, not the env-var path. What's missing, and what this file adds, is a
check that goes through the REAL env-var parsing path with BOTH candidate
values set TOGETHER (mirroring exactly what the owner's shell command will
do) and confirms the already-shipped (and already fully-tested)
``BatchCoordinator`` machinery reacts as A1.4/A1.5 measured: near-silence
mic buffers suppressed, real speech still submitted, and the low-floor
streak tier requiring the candidate's 4 consecutive drains (not the shipped
default's 2) before it rescues a quiet utterance.

HERMETIC: no daemon, no STT model, no CoreAudio, no real mic. Same
fakes-based approach as ``tests/test_batching.py`` (including its
``_wait()``-on-future + ``transcriber.calls`` pattern for observing a
submit(), since ``BatchCoordinator`` dispatches transcription on a worker
thread and only the app.py layer above it wires ``on_transcript`` to the
future's completion callback -- ``BatchCoordinator`` itself never calls
``on_transcript`` from ``submit()``).
"""

from __future__ import annotations

import time
from concurrent.futures import Future

import numpy as np
import pytest

from scarecrow.batching import BatchCoordinator, BatchCoordinatorBindings
from scarecrow.config import Config

AUDIO = np.full(10, 0.1, dtype=np.float32)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """No leftover candidate env vars leak between tests or into other files."""
    monkeypatch.delenv("SCARECROW_VAD_LOW_FLOOR_STREAK", raising=False)
    monkeypatch.delenv("SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR", raising=False)


def _set_candidate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The exact env-var pair the owner's manual test procedure sets."""
    monkeypatch.setenv("SCARECROW_VAD_LOW_FLOOR_STREAK", "4")
    monkeypatch.setenv("SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR", "0.002")


def _wait(*futures: Future | None, timeout: float = 2.0) -> None:
    """Mirrors tests/test_batching.py's _wait helper."""
    deadline = time.monotonic() + timeout
    for f in futures:
        if f is None:
            continue
        remaining = max(0.0, deadline - time.monotonic())
        f.result(timeout=remaining)


class FakeRecorder:
    """Minimal duck-typed stand-in for AudioRecorder — no hardware.

    Trimmed copy of tests/test_batching.py's FakeRecorder, scoped to only
    what this file's scenarios need (poll's drain_to_silence and the
    force-flush drain_buffer_with_energies path).
    """

    def __init__(
        self,
        *,
        drain_to_silence_result=None,
        drain_buffer_with_energies_result=None,
    ) -> None:
        self.drain_to_silence_result = drain_to_silence_result
        self.drain_buffer_with_energies_result = drain_buffer_with_energies_result

    def drain_to_silence(self, **_kwargs):
        return self.drain_to_silence_result

    def drain_buffer_with_energies(self):
        return self.drain_buffer_with_energies_result


class FakeTranscriber:
    """Trimmed copy of tests/test_batching.py's FakeTranscriber."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def transcribe_batch(
        self,
        audio,
        batch_elapsed,
        *,
        source: str = "mic",
        emit_callback: bool = True,
        max_retries: int | None = None,
    ):
        self.calls.append(
            {"audio": audio, "batch_elapsed": batch_elapsed, "source": source}
        )
        return f"{source} text"

    @property
    def consecutive_failures(self) -> int:
        return 0


def _bindings(cfg: Config, transcriber: FakeTranscriber):
    statuses: list[tuple] = []

    def on_status(message, *, error=False):
        statuses.append((message, error))

    bindings = BatchCoordinatorBindings(
        transcriber=transcriber,
        on_transcript=lambda *a, **k: None,
        on_warning=lambda message: None,
        on_error=lambda message: None,
        post_to_ui=lambda callback, *args: callback(*args),
        cfg=cfg,
        mic_muted=lambda: False,
        sys_muted=lambda: False,
        rotation_guard=lambda: False,
        on_status=on_status,
    )
    return bindings, statuses


# ---------------------------------------------------------------------------
# 1. The env-var path itself: both candidate values load together correctly.
# ---------------------------------------------------------------------------


def test_candidate_env_pair_loads_both_values_via_real_env_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_candidate_env(monkeypatch)

    cfg = Config()

    assert cfg.VAD_LOW_FLOOR_STREAK == 4
    assert cfg.VAD_MIC_ABS_ENERGY_FLOOR == 0.002


def test_shipped_defaults_match_activated_candidate_when_env_not_set() -> None:
    """Belt-and-suspenders: absent the env vars, Config() still resolves to
    today's shipped defaults (the A2.6-activated candidate values) --
    confirms this smoke test's own env-var manipulation can't leak into a
    false "defaults changed" reading."""
    cfg = Config()

    assert cfg.VAD_LOW_FLOOR_STREAK == 4
    assert cfg.VAD_MIC_ABS_ENERGY_FLOOR == 0.002


# ---------------------------------------------------------------------------
# 2. Abs-floor lever, driven by the env-derived Config, on a force-flush
#    (boundary_drain) site -- same helper A1.3/A1.6/A1.7 already certified,
#    exercised here through the real env-var-loaded Config instead of a
#    direct dataclass kwarg.
# ---------------------------------------------------------------------------


def test_candidate_config_suppresses_near_silence_boundary_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_candidate_env(monkeypatch)
    cfg = Config()
    transcriber = FakeTranscriber()
    bindings, statuses = _bindings(cfg, transcriber)
    coordinator = BatchCoordinator(bindings)
    # MEAN 0.0015 -- below the candidate 0.002 floor.
    mic = FakeRecorder(drain_buffer_with_energies_result=(AUDIO, [0.0015] * 10))

    coordinator.boundary_drain(mic, None, elapsed=10)

    assert coordinator._mic_abs_floor_suppressed_count == 1
    assert statuses == [("Suppressed 1 near-silence mic buffer(s)", False)]
    assert coordinator._mic_future is None
    assert transcriber.calls == []


def test_candidate_config_still_submits_real_speech_boundary_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_candidate_env(monkeypatch)
    cfg = Config()
    transcriber = FakeTranscriber()
    bindings, statuses = _bindings(cfg, transcriber)
    coordinator = BatchCoordinator(bindings)
    # MEAN 0.02 -- comfortably above the candidate 0.002 floor.
    mic = FakeRecorder(drain_buffer_with_energies_result=(AUDIO, [0.02] * 10))

    coordinator.boundary_drain(mic, None, elapsed=10)

    assert coordinator._mic_abs_floor_suppressed_count == 0
    assert statuses == []
    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    assert transcriber.calls[0]["source"] == "mic"


# ---------------------------------------------------------------------------
# 3. Low-floor streak lever, driven by the env-derived Config: the candidate
#    streak (4) actually requires 4 consecutive qualifying drains before
#    rescuing quiet audio -- not the shipped default's 2. Same energy shape
#    as tests/test_batching.py's streak coverage (0.001 -- below the primary
#    energy_floor of 0.0015 but above the low_floor of 0.00045).
# ---------------------------------------------------------------------------


def test_candidate_streak_requires_four_consecutive_drains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_candidate_env(monkeypatch)
    cfg = Config()
    transcriber = FakeTranscriber()
    bindings, _statuses = _bindings(cfg, transcriber)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_to_silence_result=(AUDIO, [0.001] * 10))

    for i in range(1, 4):
        coordinator.poll_drain(mic, None, elapsed=i)
        assert coordinator._mic_future is None, (
            f"must not submit before streak completes (drain {i}/4)"
        )
        assert coordinator._low_floor_streak == i

    coordinator.poll_drain(mic, None, elapsed=4)

    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
    assert transcriber.calls[0]["source"] == "mic"
    assert np.array_equal(transcriber.calls[0]["audio"], np.concatenate([AUDIO] * 4))
    assert coordinator._low_floor_streak == 0


def test_lower_streak_value_would_have_submitted_after_two(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Contrast case, explicit override (no longer the shipped default,
    which is now 4 same as the candidate): proves the streak difference
    the activated config introduces is real, not a fixture artifact -- the
    exact same energy shape submits after 2 drains at streak=2 instead
    of 4."""
    cfg = Config(VAD_LOW_FLOOR_STREAK=2)
    transcriber = FakeTranscriber()
    bindings, _statuses = _bindings(cfg, transcriber)
    coordinator = BatchCoordinator(bindings)
    mic = FakeRecorder(drain_to_silence_result=(AUDIO, [0.001] * 10))

    coordinator.poll_drain(mic, None, elapsed=1)
    assert coordinator._mic_future is None
    coordinator.poll_drain(mic, None, elapsed=2)

    assert coordinator._mic_future is not None
    _wait(coordinator._mic_future)
    assert len(transcriber.calls) == 1
