"""Regression coverage for failed precompute sidecar safety renames."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

import scarecrow.diarizer
import scarecrow.speaker_bootstrap as speaker_bootstrap


def test_failed_sidecar_rename_survives_precompute_diarize_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    """INV-4: a failed safety rename must preserve its original bytes.

    This uses the real precompute -> diarize -> failed-run-cleanup path.  The
    diarizer is reduced to deterministic in-process stubs only to avoid loading
    the model; it still attempts to produce both sidecars.
    """
    original = tmp_path / "diarization_sys.json"
    original_bytes = b'{"old": "must survive"}\n'
    original.write_bytes(original_bytes)
    (tmp_path / "audio_sys.wav").touch()
    (tmp_path / "transcript.jsonl").write_text(
        json.dumps({"type": "note", "tag": "SPEAKERS", "text": "sys:Alice"})
        + "\n"
        + json.dumps({"type": "session_end", "elapsed": 1})
        + "\n",
        encoding="utf-8",
    )

    real_replace = Path.replace

    def fail_this_safety_rename(self: Path, target: Path) -> Path:
        if self == original and target.name.startswith(
            original.name + ".pre-voiceprint.bak"
        ):
            raise OSError("simulated rename failure")
        return real_replace(self, target)

    cleanup_calls: list[set[str] | None] = []
    real_cleanup = speaker_bootstrap._cleanup_new_sidecars

    def record_cleanup(session_dir, renames, protected_names=None) -> None:
        cleanup_calls.append(protected_names)
        real_cleanup(session_dir, renames, protected_names)

    monkeypatch.setattr(Path, "replace", fail_this_safety_rename)
    monkeypatch.setattr(
        speaker_bootstrap.precompute, "_cleanup_new_sidecars", record_cleanup
    )
    monkeypatch.setattr(
        scarecrow.diarizer, "_load_pipeline", lambda *args: (object(), "cpu")
    )
    monkeypatch.setattr(
        scarecrow.diarizer, "_prepare_mono_audio", lambda audio, tmp: audio
    )
    monkeypatch.setattr(
        scarecrow.diarizer,
        "_run_diarization",
        lambda *args: (
            [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"}],
            ["SPEAKER_00"],
            np.array([[0.1] * 256]),
        ),
    )

    result = speaker_bootstrap.precompute_session(tmp_path)

    assert result.outcome == speaker_bootstrap.PrecomputeOutcome.FAILED
    assert original.name in result.detail
    assert cleanup_calls == [{original.name}]
    assert original.read_bytes() == original_bytes
    assert not (tmp_path / "embeddings_sys.json").exists()
