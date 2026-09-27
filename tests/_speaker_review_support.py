"""Shared helpers and fixtures for the test_speaker_review_* test modules."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from scarecrow.diarizer import _diarization_path
from scarecrow.speaker_library import EMBEDDING_MODEL_ID, SampleMeta, SpeakerLibrary

# ---------------------------------------------------------------------------
# Helpers shared by original + new tests
# ---------------------------------------------------------------------------


def _write_sidecar(
    session_dir: Path,
    *,
    segments: list[dict],
    segment: int = 1,
    offset: int = 0,
) -> None:
    sidecar = {
        "version": 1,
        "channel": "sys",
        "segment": segment,
        "model": "test",
        "device": "cpu",
        "num_speakers_hint": None,
        "speaker_names": [],
        "mic_speaker": "Dave",
        "segment_elapsed_offset": offset,
        "wall_time_seconds": 0.0,
        "segments": segments,
    }
    path = _diarization_path(session_dir, "sys", segment)
    path.write_text(json.dumps(sidecar), encoding="utf-8")


def _write_emb_sidecar(
    session_dir: Path,
    *,
    labels: list[str],
    embeddings: list[list[float]],
    segment: int = 1,
    channel: str = "sys",
) -> None:
    sidecar = {
        "version": 1,
        "channel": channel,
        "segment": segment,
        "model": "test",
        "embedding_model": EMBEDDING_MODEL_ID,
        "device": "cpu",
        "labels": labels,
        "embeddings": embeddings,
    }
    if segment == 1:
        path = session_dir / f"embeddings_{channel}.json"
    else:
        path = session_dir / f"embeddings_{channel}_seg{segment}.json"
    path.write_text(json.dumps(sidecar), encoding="utf-8")


def _make_two_cluster_session(session_dir: Path) -> list[dict]:
    """Set up a synthetic 2-cluster session and return matching events."""
    _write_sidecar(
        session_dir,
        segments=[
            {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
            {"start": 5.0, "end": 12.0, "speaker": "SPEAKER_01"},
        ],
    )
    return [
        {"type": "transcript", "elapsed": 2, "text": "hello there", "source": "sys"},
        {
            "type": "transcript",
            "elapsed": 7,
            "text": "right back at you my friend",
            "source": "sys",
        },
    ]


def _make_unit_vec(dim: int = 256, seed: int = 0) -> np.ndarray:
    """Create a reproducible unit vector."""
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(dim)
    return (v / np.linalg.norm(v)).astype(np.float64)


def _make_library(tmp_path: Path, model: str = EMBEDDING_MODEL_ID) -> SpeakerLibrary:
    """Create an empty library backed by tmp_path."""
    lib_path = tmp_path / "known_speakers.json"
    lib = SpeakerLibrary.load(lib_path, current_model=model)
    return lib


def _admit_sample(
    lib: SpeakerLibrary,
    name: str,
    embedding: np.ndarray,
    *,
    session: str = "2026-01-01_00-00-00",
    duration_s: float = 10.0,
) -> None:
    meta = SampleMeta(
        session=session,
        date=session[:10],
        duration_s=duration_s,
        similarity_at_admission=None,
        embedding_model=lib.embedding_model,
    )
    result = lib.admit(name, embedding, meta)
    assert result.ok, f"Unexpected gate failure: {result.reason}"


class _ScriptedInput:
    """Replays a list of canned answers in place of input()."""

    def __init__(self, answers: list[str]) -> None:
        self._answers = list(answers)
        self.prompts: list[str] = []

    def __call__(self, prompt: str = "") -> str:
        self.prompts.append(prompt)
        if not self._answers:
            raise EOFError
        return self._answers.pop(0)


class _CapturedOutput:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, msg: str = "") -> None:
        self.lines.append(msg)


# ---------------------------------------------------------------------------
# New tests — library integration
# ---------------------------------------------------------------------------


def _make_session_with_emb(
    session_dir: Path,
    *,
    labels: list[str] | None = None,
    embeddings: list[np.ndarray] | None = None,
    seg1_segments: list[dict] | None = None,
) -> list[dict]:
    """Create a one-segment session with a diarization + embeddings sidecar."""
    if labels is None:
        labels = ["SPEAKER_00", "SPEAKER_01"]
    if embeddings is None:
        embeddings = [_make_unit_vec(seed=0), _make_unit_vec(seed=1)]
    if seg1_segments is None:
        seg1_segments = [
            {"start": 0.0, "end": 8.0, "speaker": "SPEAKER_00"},
            {"start": 8.0, "end": 15.0, "speaker": "SPEAKER_01"},
        ]
    _write_sidecar(session_dir, segments=seg1_segments)
    _write_emb_sidecar(
        session_dir,
        labels=labels,
        embeddings=[e.tolist() for e in embeddings],
    )
    return [
        {"type": "transcript", "elapsed": 3, "text": "hello there", "source": "sys"},
        {"type": "transcript", "elapsed": 10, "text": "sure thing", "source": "sys"},
    ]
