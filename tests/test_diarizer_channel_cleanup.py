"""diarize_session channel selection and stale sys/mic sidecar cleanup."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import scarecrow.diarizer
from scarecrow.diarizer import (
    _diarization_path,
)

# ---------------------------------------------------------------------------
# diarize_session channel-selection logic (opt-in via empty /sp note)
# ---------------------------------------------------------------------------


class TestDiarizeSessionChannelSelection:
    """Unit-level tests for the channel/num_speakers selection logic.

    We test the *decision* path without running the actual pipeline by
    confirming that ``diarize_session`` returns False when no audio files
    exist (which is true even for a valid opt-in session in a tmp_path).
    The critical invariant is that an empty /sp note is an opt-in, not a
    skip — the function must reach the audio-file check rather than bailing
    early with "no /speakers set".
    """

    def _make_events_with_speakers(self, text: str) -> list[dict]:
        return [{"type": "note", "tag": "SPEAKERS", "text": text}]

    def test_no_speakers_note_returns_false(self, tmp_path: Path) -> None:
        """Without any /sp note the function returns False (diarization skipped)."""

        from scarecrow.diarizer import diarize_session

        messages: list[str] = []
        result = diarize_session(
            tmp_path,
            n_segments=1,
            events=[],
            sys_audio_enabled=True,
            progress_callback=messages.append,
        )
        assert result is False
        assert any("skipped" in m.lower() for m in messages)

    def test_empty_sp_note_attempts_diarization_not_skipped(
        self, tmp_path: Path
    ) -> None:
        """An empty /sp note must attempt diarization (not silently skip)."""
        from unittest.mock import patch

        from scarecrow.diarizer import diarize_session

        messages: list[str] = []
        # sys_audio_enabled=True → should pick "sys" channel; no audio file
        # present so it will fail at model load / audio-file check, but
        # crucially must NOT emit "skipped (no /speakers set)".
        with patch(
            "scarecrow.diarizer._load_pipeline", side_effect=RuntimeError("no model")
        ):
            result = diarize_session(
                tmp_path,
                n_segments=1,
                events=self._make_events_with_speakers(""),
                sys_audio_enabled=True,
                progress_callback=messages.append,
            )
        assert result is False
        assert not any("no /speakers set" in m for m in messages), (
            "empty /sp note must be an opt-in, not a skip"
        )


# ---------------------------------------------------------------------------
# diarize_session — scoped failure cleanup (Task 1.4) and stale-channel
# removal (Task 1.5)
# ---------------------------------------------------------------------------

# Mic-only speakers note: diarize_channel == "mic" when sys_audio_enabled=False.
_MIC_SPEAKERS_EVENTS: list[dict] = [
    {"type": "note", "tag": "SPEAKERS", "text": "mic:Dave"}
]

# Success return value for _run_diarization
_RUN_DIAR_OK = (
    [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"}],
    ["SPEAKER_00"],
    None,
)


def _patch_diarize_session_mic(
    monkeypatch: pytest.MonkeyPatch,
    session_dir: Path,
    *,
    n_segments: int,
    run_diarization_side_effect,
) -> None:
    """Monkeypatch the heavy pieces of diarize_session for mic-channel tests.

    - _load_pipeline → (object(), "cpu")
    - _prepare_mono_audio → identity (returns the audio path unchanged)
    - _run_diarization → controlled per ``run_diarization_side_effect``,
      which must be a callable (monkeypatch replaces the module attribute,
      so a plain function works fine).

    Audio stubs are created so _audio_path(...).exists() returns True:
      seg 1 → session_dir/audio.wav
      seg 2 → session_dir/audio_seg2.wav
    """
    monkeypatch.setattr(
        scarecrow.diarizer,
        "_load_pipeline",
        lambda *a, **k: (object(), "cpu"),
    )
    monkeypatch.setattr(
        scarecrow.diarizer,
        "_prepare_mono_audio",
        lambda audio, tmp: audio,
    )
    monkeypatch.setattr(
        scarecrow.diarizer,
        "_run_diarization",
        run_diarization_side_effect,
    )

    # Create audio stubs for each segment
    for seg in range(1, n_segments + 1):
        if seg == 1:
            (session_dir / "audio.wav").write_bytes(b"\x00")
        else:
            (session_dir / f"audio_seg{seg}.wav").write_bytes(b"\x00")


class TestDiarizeSessionScopedCleanup:
    """Task 1.4: a failure on segment N must not destroy segment <N's sidecar."""

    def test_segment_failure_preserves_completed_segments(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """seg 2 failure → seg 1 sidecar survives; only seg 2 partial output removed."""
        from scarecrow.diarizer import diarize_session

        call_count = 0

        def _run_diarization_controlled(pipeline, audio_path, num_speakers):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _RUN_DIAR_OK
            raise RuntimeError("simulated seg 2 failure")

        _patch_diarize_session_mic(
            monkeypatch,
            tmp_path,
            n_segments=2,
            run_diarization_side_effect=_run_diarization_controlled,
        )

        result = diarize_session(
            tmp_path,
            n_segments=2,
            events=_MIC_SPEAKERS_EVENTS,
            sys_audio_enabled=False,
        )

        assert result is False, "diarize_session must return False on failure"
        assert _diarization_path(tmp_path, "mic", 1).exists(), (
            "Segment 1 sidecar must survive a segment-2 failure"
        )
        assert not _diarization_path(tmp_path, "mic", 2).exists(), (
            "Segment 2 partial sidecar must be cleaned up"
        )


class TestDiarizeSessionStaleChannelCleanup:
    """Task 1.5: a channel-change re-run must remove the stale other-channel sidecar."""

    def test_channel_change_rerun_removes_stale_sidecar(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pre-existing sys sidecar removed after a successful mic diarization run."""
        from scarecrow.diarizer import _load_diarization, diarize_session

        # Write a stale sys sidecar from a hypothetical previous run
        stale_sys_path = _diarization_path(tmp_path, "sys", 1)
        stale_sys_path.write_text(
            json.dumps({"channel": "sys", "segment": 1}), encoding="utf-8"
        )

        _patch_diarize_session_mic(
            monkeypatch,
            tmp_path,
            n_segments=1,
            run_diarization_side_effect=lambda *a, **k: _RUN_DIAR_OK,
        )

        result = diarize_session(
            tmp_path,
            n_segments=1,
            events=_MIC_SPEAKERS_EVENTS,
            sys_audio_enabled=False,
        )

        assert result is True, "diarize_session must return True on success"
        assert not stale_sys_path.exists(), (
            "Stale sys sidecar must be removed after mic diarization"
        )
        loaded = _load_diarization(tmp_path, 1)
        assert loaded is not None, "_load_diarization must find the mic sidecar"
        assert loaded["channel"] == "mic", (
            "_load_diarization must return the fresh mic result, "
            "not the stale sys sidecar"
        )


def qualified_producer(tmp_path, monkeypatch, *, before_return=None):
    """Run the actual producer with generated C raw inputs and fake inference."""
    import hashlib

    from tests.test_poststop_reconciliation import seed, write_rows

    directory, _, rows = seed(tmp_path)
    raw_lines = []
    for index, raw in enumerate(
        (directory / "transcript.jsonl").read_bytes().splitlines()
    ):
        event = json.loads(raw)
        for key in ("run_id", "segment_id", "cluster_label", "membership_proven"):
            event.pop(key)
        line = (json.dumps(event) + "\n").encode()
        raw_lines.append(line)
        rows[index]["source_digest"] = hashlib.sha256(line).hexdigest()
    (directory / "transcript.jsonl").write_bytes(b"".join(raw_lines))
    write_rows(directory, rows)
    monkeypatch.setattr(
        scarecrow.diarizer, "_load_pipeline", lambda *_: (object(), "cpu")
    )
    monkeypatch.setattr(
        scarecrow.diarizer, "_prepare_mono_audio", lambda audio, _: audio
    )

    def generate(*_):
        if before_return is not None:
            before_return(directory)
        return (
            [{"start": 0.0, "end": 0.01, "speaker": "SPEAKER_00"}],
            ["SPEAKER_00"],
            None,
        )

    monkeypatch.setattr(scarecrow.diarizer, "_run_diarization", generate)
    return directory


def run_qualified_producer(directory):
    return scarecrow.diarizer.diarize_session(
        directory,
        n_segments=2,
        events=[{"type": "note", "tag": "SPEAKERS", "text": ""}],
        sys_audio_enabled=True,
    )


def test_real_producer_qualified_raw_inputs_reach_consumer(tmp_path, monkeypatch):
    from scarecrow.recording_document_store import RecordingDocumentStore

    directory = qualified_producer(tmp_path, monkeypatch)
    original = (directory / "transcript.jsonl").read_bytes()
    assert run_qualified_producer(directory)
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document("recording")
    first = json.loads((directory / "diarization_sys.json").read_bytes())
    assert (
        first["run_id"] == first["archive_reconciliation"]["binding"]["invocation_id"]
    )
    assert doc.entries[0].run_id == first["run_id"]
    assert all(entry.membership_proven for entry in doc.entries)
    assert [entry.speaker for entry in doc.entries] == ["Avery", "Blair"]
    assert (directory / "transcript.jsonl").read_bytes() == original


@pytest.mark.parametrize("change", ["input", "context"])
def test_real_producer_input_or_context_change_cannot_publish_receipt(
    tmp_path, monkeypatch, change
):
    import numpy as np
    import soundfile as sf

    from scarecrow.recording_document_store import RecordingDocumentStore

    def changed(directory):
        if change == "input":
            sf.write(
                directory / "audio_sys.wav", np.ones(30) * 0.2, 1000, subtype="PCM_16"
            )
        else:
            path = directory / "archive_spans.json"
            value = json.loads(path.read_bytes())
            value["assets"][0]["contexts"][0]["config_digest"] = "b" * 64
            path.write_text(json.dumps(value))

    directory = qualified_producer(tmp_path, monkeypatch, before_return=changed)
    assert run_qualified_producer(directory)
    sidecar = json.loads((directory / "diarization_sys.json").read_bytes())
    assert "archive_reconciliation" not in sidecar
    assert (
        sidecar["archive_reconciliation_unavailable"] == "input_or_frame_axis_changed"
    )
    assert (
        not RecordingDocumentStore(tmp_path)
        .load_document("recording")
        .entries[0]
        .membership_proven
    )


def test_real_producer_run_identity_change_refuses_membership(tmp_path, monkeypatch):
    from scarecrow.recording_document_store import RecordingDocumentStore

    directory = qualified_producer(tmp_path, monkeypatch)
    assert run_qualified_producer(directory)
    path = directory / "diarization_sys.json"
    value = json.loads(path.read_bytes())
    value["run_id"] = "foreign-run"
    path.write_text(json.dumps(value))
    assert (
        not RecordingDocumentStore(tmp_path)
        .load_document("recording")
        .entries[0]
        .membership_proven
    )


def test_human_decision_survives_new_actual_invocation(tmp_path, monkeypatch):
    from scarecrow.recording_document_store import RecordingDocumentStore

    directory = qualified_producer(tmp_path, monkeypatch)
    assert run_qualified_producer(directory)
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document("recording")
    entry = doc.entries[0]
    store.recording_voice_assign(
        "recording",
        run_id=entry.run_id,
        segment_id="1",
        source="sys",
        cluster_label="SPEAKER_00",
        name="Human choice",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
        mutation_id="human-before-rerun",
        remember=False,
    )
    assert run_qualified_producer(directory)
    updated = store.load_document("recording")
    assert updated.entries[0].run_id != entry.run_id
    assert [row.speaker for row in updated.entries] == ["Human choice", "Blair"]
