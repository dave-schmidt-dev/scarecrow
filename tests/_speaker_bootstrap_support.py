"""Shared helpers and fixtures for the test_speaker_bootstrap_* test modules."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from scarecrow.diarizer import _SEG_OVERRIDES_FILENAME
from scarecrow.speaker_bootstrap import (
    _CURRENT_MODEL,
)
from scarecrow.speaker_library import SpeakerLibrary

# ---------------------------------------------------------------------------
# Transcript / fixture helpers
# ---------------------------------------------------------------------------


def _write_transcript(session_dir: Path, events: list[dict]) -> Path:
    """Write *events* as JSONL to ``transcript.jsonl``."""
    path = session_dir / "transcript.jsonl"
    path.write_text(
        "\n".join(json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )
    return path


def _complete_transcript(extra_events: list[dict] | None = None) -> list[dict]:
    """Return a minimal complete transcript (has ``session_end``)."""
    events: list[dict] = []
    if extra_events:
        events.extend(extra_events)
    events.append({"type": "session_end", "elapsed": 30})
    return events


def _touch_audio(session_dir: Path, filename: str = "audio.wav") -> Path:
    """Create an empty audio stub so ``_has_audio`` returns True."""
    p = session_dir / filename
    p.touch()
    return p


def _write_diar_sidecar(
    session_dir: Path,
    channel: str = "sys",
    segment: int = 1,
) -> Path:
    """Write a minimal diarization sidecar."""
    name = (
        f"diarization_{channel}.json"
        if segment == 1
        else f"diarization_{channel}_seg{segment}.json"
    )
    path = session_dir / name
    sidecar = {
        "version": 1,
        "channel": channel,
        "segment": segment,
        "model": "pyannote/speaker-diarization-3.1",
        "device": "cpu",
        "num_speakers_hint": None,
        "speaker_names": [],
        "mic_speaker": None,
        "segment_elapsed_offset": 0,
        "wall_time_seconds": 1.0,
        "segments": [{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"}],
    }
    path.write_text(json.dumps(sidecar), encoding="utf-8")
    return path


def _write_emb_sidecar(
    session_dir: Path,
    channel: str = "sys",
    segment: int = 1,
    embedding_model: str = _CURRENT_MODEL,
) -> Path:
    """Write a minimal embeddings sidecar."""
    name = (
        f"embeddings_{channel}.json"
        if segment == 1
        else f"embeddings_{channel}_seg{segment}.json"
    )
    path = session_dir / name
    sidecar = {
        "version": 1,
        "channel": channel,
        "segment": segment,
        "model": "pyannote/speaker-diarization-3.1",
        "embedding_model": embedding_model,
        "device": "cpu",
        "labels": ["SPEAKER_00"],
        "embeddings": [[0.1] * 256],
    }
    path.write_text(json.dumps(sidecar), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# label_session test helpers
# ---------------------------------------------------------------------------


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


def _make_library(tmp_path: Path) -> SpeakerLibrary:
    """Return a fresh empty SpeakerLibrary backed by *tmp_path*."""
    lib_path = tmp_path / "known_speakers.json"
    return SpeakerLibrary.load(lib_path)


def _write_label_fixture(
    session_dir: Path,
    *,
    channel: str = "sys",
    n_segments: int = 1,
    labels_per_seg: list[list[str]] | None = None,
    mic_speaker: str | None = None,
    speaker_names: list[str] | None = None,
    emb_duration_s: float = 10.0,
) -> None:
    """Write diarization + embeddings sidecars for a label_session fixture.

    Each cluster gets a non-zero random embedding (seeded by label+seg for
    reproducibility) and ``emb_duration_s`` speaking duration.

    Args:
        session_dir: Target session directory.
        channel: Audio channel (``"sys"`` or ``"mic"``).
        n_segments: Number of segments.
        labels_per_seg: Per-segment cluster label lists.  Defaults to
            ``[["SPEAKER_00", "SPEAKER_01"]]`` per segment.
        mic_speaker: Value for ``mic_speaker`` in the sidecar.
        speaker_names: Legacy ``speaker_names`` hint list.
        emb_duration_s: Duration (seconds) to assign each cluster.
    """
    if labels_per_seg is None:
        labels_per_seg = [["SPEAKER_00", "SPEAKER_01"]] * n_segments

    for seg_idx, labels in enumerate(labels_per_seg, 1):
        # Diarization sidecar
        diar_segs = []
        t = 0.0
        for lbl in labels:
            diar_segs.append({"start": t, "end": t + emb_duration_s, "speaker": lbl})
            t += emb_duration_s + 1.0

        if seg_idx == 1:
            diar_name = f"diarization_{channel}.json"
            emb_name = f"embeddings_{channel}.json"
        else:
            diar_name = f"diarization_{channel}_seg{seg_idx}.json"
            emb_name = f"embeddings_{channel}_seg{seg_idx}.json"

        sidecar: dict = {
            "version": 1,
            "channel": channel,
            "segment": seg_idx,
            "model": "pyannote/speaker-diarization-3.1",
            "device": "cpu",
            "num_speakers_hint": None,
            "speaker_names": speaker_names or [],
            "mic_speaker": mic_speaker,
            "segment_elapsed_offset": (seg_idx - 1) * 120,
            "wall_time_seconds": 1.0,
            "segments": diar_segs,
        }
        (session_dir / diar_name).write_text(json.dumps(sidecar), encoding="utf-8")

        # Embeddings sidecar — one non-zero row per label
        rng = np.random.default_rng(seg_idx * 100)
        embeddings = rng.standard_normal((len(labels), 256)).tolist()
        emb_sidecar: dict = {
            "version": 1,
            "channel": channel,
            "segment": seg_idx,
            "model": "pyannote/speaker-diarization-3.1",
            "embedding_model": _CURRENT_MODEL,
            "device": "cpu",
            "labels": labels,
            "embeddings": embeddings,
        }
        (session_dir / emb_name).write_text(json.dumps(emb_sidecar), encoding="utf-8")

    # Minimal complete transcript — include segment_boundary events so
    # _count_segments returns the correct n_segments value.
    events: list[dict] = []
    for seg_idx in range(1, n_segments + 1):
        offset = (seg_idx - 1) * 120
        if seg_idx > 1:
            events.append(
                {
                    "type": "segment_boundary",
                    "segment": seg_idx,
                    "elapsed": offset,
                }
            )
        events.append(
            {
                "type": "transcript",
                "elapsed": offset + 2,
                "text": f"hello from segment {seg_idx}",
                "source": channel,
            }
        )
    events.append({"type": "session_end", "elapsed": n_segments * 120})
    (session_dir / "transcript.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )


def _provenance(session_dir: Path) -> dict:
    """Load and return the speakers_segments.json content."""
    p = session_dir / _SEG_OVERRIDES_FILENAME
    return json.loads(p.read_text(encoding="utf-8"))


def _flat_overrides(session_dir: Path) -> dict | None:
    """Load speakers.json mappings or return None if absent."""
    p = session_dir / "speakers.json"
    if not p.exists():
        return None
    data = json.loads(p.read_text(encoding="utf-8"))
    return data.get("mappings")


# ---------------------------------------------------------------------------
# TestManagementVerbs — 15 required cases (Task 5.2)
# ---------------------------------------------------------------------------


def _seed_library(tmp_path: Path, speakers: dict[str, int]) -> SpeakerLibrary:
    """Return a SpeakerLibrary pre-populated with *speakers* (name → n_samples).

    Each sample gets a distinct non-zero random embedding (seeded for
    reproducibility) and a 10 s duration so it clears the admission gate.

    Args:
        tmp_path: Directory to place ``known_speakers.json``.
        speakers: Mapping of speaker name to desired sample count.

    Returns:
        Saved :class:`SpeakerLibrary` instance.
    """
    from scarecrow.speaker_library import SampleMeta

    lib_path = tmp_path / "known_speakers.json"
    lib = SpeakerLibrary.load(lib_path)
    rng = np.random.default_rng(seed=77)
    for name, n in speakers.items():
        for i in range(n):
            emb = rng.standard_normal(256)
            meta = SampleMeta(
                session=f"2026-01-0{i + 1}_10-00-00",
                date=f"2026-01-0{i + 1}",
                duration_s=10.0,
                similarity_at_admission=None,
                embedding_model=_CURRENT_MODEL,
            )
            lib.admit(name, emb, meta)
    lib.save()
    return lib


def _write_rebuild_fixture(
    session_dir: Path,
    speaker_name: str,
    n_clusters: int = 1,
    duration_s: float = 10.0,
    channel: str = "sys",
) -> None:
    """Write diarization + embeddings sidecars + provenance for rebuild tests.

    Creates one segment with *n_clusters* speaker clusters, all assigned to
    *speaker_name* in speakers_segments.json.

    Args:
        session_dir: Target session directory (must already exist).
        speaker_name: Name to assign to all clusters.
        n_clusters: Number of speaker clusters to create.
        duration_s: Duration per cluster in seconds.
        channel: Audio channel.
    """
    labels = [f"SPEAKER_{i:02d}" for i in range(n_clusters)]

    # Diarization sidecar
    diar_segs = []
    t = 0.0
    for lbl in labels:
        diar_segs.append({"start": t, "end": t + duration_s, "speaker": lbl})
        t += duration_s + 1.0

    diar_sidecar = {
        "version": 1,
        "channel": channel,
        "segment": 1,
        "model": "pyannote/speaker-diarization-3.1",
        "device": "cpu",
        "num_speakers_hint": None,
        "speaker_names": [],
        "mic_speaker": None,
        "segment_elapsed_offset": 0,
        "wall_time_seconds": 1.0,
        "segments": diar_segs,
    }
    (session_dir / f"diarization_{channel}.json").write_text(
        json.dumps(diar_sidecar), encoding="utf-8"
    )

    # Embeddings sidecar
    rng = np.random.default_rng(seed=hash(session_dir.name) % (2**32))
    embeddings = rng.standard_normal((n_clusters, 256)).tolist()
    emb_sidecar = {
        "version": 1,
        "channel": channel,
        "segment": 1,
        "embedding_model": _CURRENT_MODEL,
        "labels": labels,
        "embeddings": embeddings,
    }
    (session_dir / f"embeddings_{channel}.json").write_text(
        json.dumps(emb_sidecar), encoding="utf-8"
    )

    # Provenance sidecar
    seg_decisions = {lbl: speaker_name for lbl in labels}
    prov = {"version": 1, "segments": {"1": seg_decisions}}
    (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
        json.dumps(prov), encoding="utf-8"
    )
