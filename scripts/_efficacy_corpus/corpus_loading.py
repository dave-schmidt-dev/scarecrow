"""Load the labeled clip corpus from disk and validate it isn't degenerate."""

from __future__ import annotations

import json
import wave
from pathlib import Path

import numpy as np

from .constants_models import (
    EXPECTED_SILENCE,
    EXPECTED_SPEECH,
    LABELS_FILENAME,
    CorpusSchemaError,
)


def check_corpus_schema(labels: dict[str, str]) -> None:
    """Refuse to proceed against a degenerate corpus.

    Runs before any transcription. Operates on the already-resolved label
    mapping (i.e. after skipping files missing from ``labels.json`` or
    unreadable/zero-frame clips), since a corpus that degenerates only after
    those skips is just as unusable as one that started that way.

    Args:
        labels: Mapping of clip filename to ground-truth label
            (``EXPECTED_SILENCE`` or ``EXPECTED_SPEECH``) for clips that will
            actually be analyzed.

    Raises:
        CorpusSchemaError: If there are zero clips, or if every clip shares
            a single label (missing coverage of the other label).
    """
    if len(labels) == 0:
        raise CorpusSchemaError(
            "Corpus schema check failed: no labeled clips to analyze. "
            "Harvest a corpus (see Task A.5) before running the efficacy script."
        )

    distinct_labels = set(labels.values())
    if len(distinct_labels) < 2:
        (only_label,) = distinct_labels
        raise CorpusSchemaError(
            "Corpus schema check failed: all "
            f"{len(labels)} clip(s) share the single label {only_label!r}. "
            f"A meaningful hallucination count needs both {EXPECTED_SILENCE!r} "
            f"and {EXPECTED_SPEECH!r} clips represented."
        )


def _read_wav_float32(path: Path) -> tuple[np.ndarray, int]:
    """Read a 16-bit PCM WAV file as float32 samples in [-1, 1].

    Args:
        path: Path to a mono, 16-bit PCM WAV file.

    Returns:
        Tuple of (audio, sample_rate). ``audio`` is empty if the file has
        zero frames.
    """
    with wave.open(str(path), "rb") as wf:
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)
    audio = np.frombuffer(raw, "<i2").astype(np.float32) / 32768.0
    return audio, sample_rate


def load_labeled_clips(corpus_dir: Path) -> dict[str, str]:
    """Resolve the corpus's label mapping to clips that are actually usable.

    Skips filenames present in ``labels.json`` but missing from disk, and
    clips that are unreadable or contain zero frames.

    Args:
        corpus_dir: Directory containing corpus WAV files and
            ``labels.json``.

    Returns:
        Mapping of usable clip filename to its ground-truth label.
    """
    labels_path = corpus_dir / LABELS_FILENAME
    with open(labels_path) as f:
        raw = json.load(f)
    all_labels: dict[str, str] = raw["labels"]

    resolved: dict[str, str] = {}
    for filename, label in all_labels.items():
        clip_path = corpus_dir / filename
        if not clip_path.exists():
            continue
        try:
            audio, _ = _read_wav_float32(clip_path)
        except Exception:
            continue
        if audio.size == 0:
            continue
        resolved[filename] = label
    return resolved
