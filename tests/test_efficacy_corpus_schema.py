"""Unit tests for the Phase C efficacy corpus schema check (Task C.2).

Hermetic: no STT model load, no real corpus on disk, no CoreAudio. Exercises
only ``check_corpus_schema`` from ``scripts/efficacy_hallucination_corpus.py``
against synthetic label mappings, asserting it refuses degenerate corpora
(zero clips, single-label corpora) and accepts a healthy mixed corpus.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Mirror the import mechanism from tests/test_cleanup.py.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from efficacy_hallucination_corpus import (  # noqa: E402
    CorpusSchemaError,
    check_corpus_schema,
)


def test_empty_corpus_refused() -> None:
    with pytest.raises(CorpusSchemaError, match="no labeled clips"):
        check_corpus_schema({})


def test_all_one_label_corpus_refused() -> None:
    labels = {
        "a.wav": "EXPECTED_SILENCE",
        "b.wav": "EXPECTED_SILENCE",
    }
    with pytest.raises(CorpusSchemaError, match="share the single label"):
        check_corpus_schema(labels)


def test_all_one_label_corpus_refused_single_clip() -> None:
    """A single clip is also a single-label corpus, not the zero-clip case."""
    labels = {"a.wav": "EXPECTED_SPEECH"}
    with pytest.raises(CorpusSchemaError, match="share the single label"):
        check_corpus_schema(labels)


def test_healthy_mixed_corpus_accepted() -> None:
    labels = {
        "a.wav": "EXPECTED_SILENCE",
        "b.wav": "EXPECTED_SPEECH",
        "c.wav": "EXPECTED_SILENCE",
    }
    check_corpus_schema(labels)  # must not raise
