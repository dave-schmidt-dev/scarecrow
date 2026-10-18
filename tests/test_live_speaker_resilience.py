"""Live speaker detection survives embedder errors (audit R5, R6).

R6: after a timeout the child may still answer the abandoned request, so the
next read would return the previous turn's voice. R5: one embed error used to
stop speaker detection for the whole session.
"""

from __future__ import annotations

import contextlib
import multiprocessing
from types import SimpleNamespace

import numpy as np
import pytest

from scarecrow.live_speaker_detection import NOTICE, LiveSpeakerDetector
from scarecrow.live_speaker_embedder import (
    MAX_EMBED_FAILURES,
    EmbedderSlot,
    EmbedderUnavailableError,
    ProcessEmbedder,
)
from tests.test_live_speaker_detection import (
    RATE,
    FakeEmbedder,
    detects,
    tone,
    unit,
    wait_for,
)


def _embedder_on_pipe(job_timeout: float = 0.05):
    """A ``ProcessEmbedder`` wired to an in-process pipe instead of a child."""
    parent, child = multiprocessing.Pipe()
    embedder = object.__new__(ProcessEmbedder)
    embedder._conn = parent
    embedder._proc = SimpleNamespace(is_alive=lambda: False)
    embedder._timeouts = (1.0, job_timeout)
    embedder.job_timeout = job_timeout
    embedder._ready = True
    embedder._dead = False
    return embedder, child


def test_timed_out_embedder_never_returns_the_abandoned_reply() -> None:
    embedder, child = _embedder_on_pipe()
    pcm = np.zeros(256, np.float32)  # fits the pipe buffer unread
    with pytest.raises(EmbedderUnavailableError):
        embedder.embed(pcm, RATE)  # nobody answers in time
    assert child.recv()[0] == "embed"
    # The late reply to the abandoned request; the pipe is already closed.
    with contextlib.suppress(OSError):
        child.send(("ok", unit(0)))
    with pytest.raises(EmbedderUnavailableError):
        embedder.embed(pcm, RATE)


def test_model_error_reply_keeps_the_pipe_usable() -> None:
    embedder, child = _embedder_on_pipe(job_timeout=1.0)
    pcm = np.zeros(256, np.float32)  # fits the pipe buffer unread
    child.send(("error", "ValueError: synthetic bad window"))
    with pytest.raises(RuntimeError, match="synthetic bad window"):
        embedder.embed(pcm, RATE)
    child.send(("ok", unit(3)))
    assert np.argmax(embedder.embed(pcm, RATE)) == 3


class _DyingEmbedder(FakeEmbedder):
    def embed(self, pcm, sample_rate):
        raise EmbedderUnavailableError("synthetic child timeout")


def test_dead_embedder_skips_one_turn_and_respawns(tmp_path) -> None:
    dying, healthy = _DyingEmbedder([]), FakeEmbedder([unit(0)])
    spawned = [dying, healthy]
    notices: list[str] = []
    det = LiveSpeakerDetector(
        embedder_factory=lambda: spawned.pop(0),
        library_loader=lambda: None,
        on_notice=notices.append,
    )
    det.begin(tmp_path)
    assert det.submit("line_0", "mic", tone(2), RATE)
    wait_for(lambda: dying.closed)
    assert det.submit("line_1", "mic", tone(2), RATE)
    wait_for(lambda: det.embeddings >= 1)
    wait_for(lambda: len(detects(tmp_path)) >= 1)
    det.end()
    assert [op["entry_id"] for op in detects(tmp_path)] == ["line_1"]
    assert notices == [] and spawned == []


def test_failure_budget_stops_detection_with_one_notice(tmp_path) -> None:
    built: list[_DyingEmbedder] = []

    def factory():
        built.append(_DyingEmbedder([]))
        return built[-1]

    notices: list[str] = []
    det = LiveSpeakerDetector(
        embedder_factory=factory,
        library_loader=lambda: None,
        on_notice=notices.append,
        queue_size=MAX_EMBED_FAILURES + 1,
    )
    det.begin(tmp_path)
    for index in range(MAX_EMBED_FAILURES):
        assert det.submit(f"line_{index}", "mic", tone(2), RATE)
    wait_for(lambda: notices)
    assert not det.submit("late", "mic", tone(2), RATE)
    det.end()
    assert notices == [NOTICE]
    assert len(built) == MAX_EMBED_FAILURES and all(e.closed for e in built)


def test_slot_never_hands_an_embedder_to_an_ended_session() -> None:
    embedder = FakeEmbedder([])
    slot = EmbedderSlot(lambda: embedder)
    assert slot.get(lambda: True) is embedder
    # The session ended: the cached embedder is not handed out to it.
    assert slot.get(lambda: False) is None
    slot.drop()
    assert embedder.closed and slot.current is None
    # A child that finishes starting after the session ended is closed.
    late = FakeEmbedder([])
    assert EmbedderSlot(lambda: late).get(lambda: False) is None
    assert late.closed


def test_stale_failure_never_closes_the_replacement_embedder(tmp_path) -> None:
    det = LiveSpeakerDetector(
        embedder_factory=lambda: FakeEmbedder([]),
        library_loader=lambda: None,
        on_notice=lambda _notice: None,
    )
    det.begin(tmp_path)
    try:
        state = det._session
        failed, replacement = FakeEmbedder([]), FakeEmbedder([])
        state.embedder = failed  # the turn failed on this one
        det._embedder._embedder = replacement  # teardown swapped it meanwhile
        assert det._skip_failed_turn(state, EmbedderUnavailableError("late"))
        state.embed_failures = MAX_EMBED_FAILURES
        det._skip_failed_turn(state, EmbedderUnavailableError("late"))  # _fail
        assert det._embedder.current is replacement and not replacement.closed
    finally:
        det.end()


def test_slot_drop_with_an_expected_embedder_spares_any_other() -> None:
    embedder = FakeEmbedder([])
    slot = EmbedderSlot(lambda: embedder)
    assert slot.get(lambda: True) is embedder
    slot.drop(FakeEmbedder([]))
    assert slot.current is embedder and not embedder.closed
    slot.drop(embedder)
    assert slot.current is None and embedder.closed
