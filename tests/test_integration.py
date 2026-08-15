"""Opt-in smoke test for the daemon-backed batch transcription path."""

from __future__ import annotations

import signal

import numpy as np
import pytest

from scarecrow.transcriber import Transcriber, TranscriberBindings


@pytest.mark.integration
def test_batch_transcription_round_trips_through_the_speech_daemon() -> None:
    """Drive a batch through the real ``Transcriber`` against a live daemon.

    Deliberately outside ``scripts/run_test_suite.sh``: ``preload_batch_model()``
    is scarecrow's daemon readiness probe and raises ``RuntimeError`` when
    nothing is listening, so this cannot run in the hermetic gate without making
    a running speech daemon a prerequisite of the whole suite.  Run it
    explicitly with ``pytest tests/test_integration.py -m integration``.

    No model is loaded in this process — the daemon owns it (M1), and
    ``scripts/check_repo_policy.py`` enforces that the transcriber never imports
    one.  Synthetic audio is therefore sufficient: what this proves is that a
    full ``prepare -> preload -> transcribe -> shutdown`` round trip completes
    against a real daemon without routing anything to ``on_error``, not that any
    particular words come back.
    """
    batches: list[str] = []
    errors: list[tuple[str, str]] = []

    transcriber = Transcriber(
        TranscriberBindings(
            on_batch_result=lambda text, elapsed: batches.append(text),
            on_error=lambda source, message: errors.append((source, message)),
        )
    )

    def _timeout_handler(signum, frame):
        raise TimeoutError(
            "daemon batch round trip timed out after 30s; "
            "the daemon or its inference path regressed"
        )

    # Seeded so a failure is reproducible rather than depending on whatever
    # noise this run happened to generate.
    audio = (np.random.default_rng(0).standard_normal(32000) * 0.01).astype(np.float32)

    signal.signal(signal.SIGALRM, _timeout_handler)
    signal.alarm(30)
    try:
        transcriber.prepare()
        transcriber.preload_batch_model()
        result = transcriber.transcribe_batch(audio, batch_elapsed=30)
        transcriber.shutdown()
    finally:
        signal.alarm(0)

    assert errors == []
    # transcribe_batch returns None only on the error path, so this is the
    # round trip's own verdict rather than an absence of complaints.  It
    # deliberately does not assert on `batches`: noise transcribes to "" (and
    # _is_hallucination filters the near misses), and `if text and
    # emit_callback` means an empty result never fires the callback at all.
    assert result is not None, f"daemon round trip failed (batches={batches})"
