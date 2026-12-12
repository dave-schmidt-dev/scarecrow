"""Receipt-bound speaker projection for generic audio imports."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scarecrow.diarizer import diarize_session
from scarecrow.recording_document import (
    DocumentValidationError,
    RecordingDocumentError,
)
from scarecrow.recording_document_projection import project_recording_document
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session_layout import diarization_path
from tests._audio_import_fixtures import seed_import


def _write_import_sidecar(
    session: Path,
    *,
    labels: list[tuple[float, float, str]] | None = None,
    audio_digest: str | None = None,
) -> None:
    from scarecrow.audio_import_receipt import validate_audio_import

    audio_receipt = validate_audio_import(session)
    sidecar = {
        "version": 1,
        "run_id": "synthetic-run",
        "channel": "sys",
        "segment": 1,
        "audio_sha256": audio_digest or audio_receipt["audio_sha256"],
        "segments": [
            {"start": start, "end": end, "speaker": speaker}
            for start, end, speaker in (
                labels or [(0.0, 1.0, "SPEAKER_00"), (1.0, 2.0, "SPEAKER_01")]
            )
        ],
    }
    path = diarization_path(session, "sys", 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sidecar), encoding="utf-8")
    path.chmod(0o600)


def test_import_uses_frame_ranges_and_keeps_sys_identity(tmp_path: Path) -> None:
    session = seed_import(tmp_path)
    _write_import_sidecar(session)
    store = RecordingDocumentStore(tmp_path)

    document = store.load_document(session.name)
    imported_entry = next(
        entry for entry in document.entries if entry.entry_type == "transcript"
    )
    assert imported_entry.source == "sys"
    assert imported_entry.is_audio_import
    assert imported_entry.membership_proven
    assert imported_entry.run_id == "synthetic-run"
    assert imported_entry.segment_id == "1"
    assert imported_entry.cluster_label == "SPEAKER_01"

    projected = project_recording_document(document)
    projected_entry = next(
        entry for entry in projected["entries"] if entry["entry_type"] == "transcript"
    )
    assert projected_entry["source"] == "sys"
    assert projected_entry["speaker"] == "Speaker B"
    summary = document.to_summary_dict()
    assert summary["origin"] == "audio-file-import"
    assert summary["display_label"] == "Imported"

    store.recording_voice_assign(
        session.name,
        run_id="synthetic-run",
        segment_id="1",
        source="sys",
        cluster_label="SPEAKER_01",
        name="Jordan",
        expected_revision=document.revision,
        expected_source_sha256=document.source_sha256,
        mutation_id="synthetic-name",
    )
    named = store.load_document(session.name)
    named_projection = project_recording_document(named)
    named_entry = next(
        entry
        for entry in named_projection["effective_transcript"]
        if entry["entry_type"] == "transcript"
    )
    assert named_entry["source"] == "sys"
    assert named_entry["speaker"] == "Jordan"
    assert named.to_summary_dict()["display_label"] == "Imported"
    assert (
        json.loads((session / "transcript.jsonl").read_text().splitlines()[1])["source"]
        == "sys"
    )


@pytest.mark.parametrize(
    "labels",
    [
        [(0.0, 0.5, "SPEAKER_00")],
        [(0.0, 2.0, "SPEAKER_00"), (0.5, 1.5, "SPEAKER_01")],
    ],
)
def test_import_gap_or_overlap_stays_unassigned(tmp_path: Path, labels) -> None:
    session = seed_import(tmp_path, ranges=[(8_000, 24_000)])
    _write_import_sidecar(session, labels=labels)
    document = RecordingDocumentStore(tmp_path).load_document(session.name)
    entry = next(row for row in document.entries if row.entry_type == "transcript")
    assert entry.is_audio_import
    assert not entry.membership_proven
    assert entry.run_id is None
    assert entry.cluster_label is None


def test_stale_import_sidecar_does_not_assign_speaker(tmp_path: Path) -> None:
    session = seed_import(tmp_path)
    _write_import_sidecar(session, audio_digest="0" * 64)
    document = RecordingDocumentStore(tmp_path).load_document(session.name)
    entry = next(row for row in document.entries if row.entry_type == "transcript")
    assert not entry.membership_proven
    assert entry.cluster_label is None


def test_changed_import_audio_fails_document_validation(tmp_path: Path) -> None:
    session = seed_import(tmp_path)
    audio = session / "audio_sys.wav"
    changed = bytearray(audio.read_bytes())
    changed[-1] = 1
    audio.write_bytes(changed)

    with pytest.raises(ValueError, match="audio_digest_mismatch"):
        RecordingDocumentStore(tmp_path).load_document(session.name)


@pytest.mark.parametrize(
    "artifact", ["audio_import.json", "audio_sys.wav", "transcript.jsonl"]
)
def test_missing_import_dependency_is_a_validation_error(
    tmp_path: Path, artifact: str
) -> None:
    session = seed_import(tmp_path)
    (session / artifact).unlink()

    with pytest.raises(
        DocumentValidationError, match="audio import artifact is missing"
    ):
        RecordingDocumentStore(tmp_path).load_document(session.name)


def test_diarization_publishes_only_receipt_bound_audio_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scarecrow.diarizer

    session = seed_import(tmp_path)
    monkeypatch.setattr(
        scarecrow.diarizer, "_load_pipeline", lambda *_a, **_k: (object(), "cpu")
    )
    monkeypatch.setattr(
        scarecrow.diarizer, "_prepare_mono_audio", lambda audio, _tmp: audio
    )
    monkeypatch.setattr(
        scarecrow.diarizer,
        "_run_diarization",
        lambda *_a, **_k: (
            [{"start": 0.0, "end": 2.0, "speaker": "SPEAKER_00"}],
            ["SPEAKER_00"],
            None,
        ),
    )
    assert diarize_session(
        session,
        n_segments=1,
        events=[{"type": "note", "tag": "SPEAKERS", "text": ""}],
        sys_audio_enabled=False,
    )
    sidecar = json.loads(diarization_path(session, "sys", 1).read_text())
    from scarecrow.audio_import_receipt import validate_audio_import

    assert sidecar["audio_sha256"] == validate_audio_import(session)["audio_sha256"]


def test_diarization_refuses_audio_changed_during_model_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scarecrow.diarizer

    session = seed_import(tmp_path)
    monkeypatch.setattr(
        scarecrow.diarizer, "_load_pipeline", lambda *_a, **_k: (object(), "cpu")
    )
    monkeypatch.setattr(
        scarecrow.diarizer, "_prepare_mono_audio", lambda audio, _tmp: audio
    )

    def mutate_audio(*_args, **_kwargs):
        audio = session / "audio_sys.wav"
        changed = bytearray(audio.read_bytes())
        changed[-1] = 1
        audio.write_bytes(changed)
        return (
            [{"start": 0.0, "end": 2.0, "speaker": "SPEAKER_00"}],
            ["SPEAKER_00"],
            None,
        )

    monkeypatch.setattr(scarecrow.diarizer, "_run_diarization", mutate_audio)
    assert not diarize_session(
        session,
        n_segments=1,
        events=[{"type": "note", "tag": "SPEAKERS", "text": ""}],
        sys_audio_enabled=True,
    )
    assert not diarization_path(session, "sys", 1).exists()


def test_status_evidence_is_event_free_and_distinct_from_document_proofs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generic status evidence never parses events and owns its own cache."""
    import scarecrow.audio_import_receipt as receipt_module
    from scarecrow.recording_audio_import_document import verify_audio_import_status
    from scarecrow.recording_document_io import ImportVerificationCache

    session = seed_import(tmp_path)
    receipt = json.loads((session / "audio_import.json").read_text())
    cache = ImportVerificationCache()
    parses: list[bool] = []
    real_transcript_info = receipt_module._transcript_info

    def counting(fd, bound_receipt, *, include_events):
        parses.append(include_events)
        return real_transcript_info(fd, bound_receipt, include_events=include_events)

    monkeypatch.setattr(receipt_module, "_transcript_info", counting)

    evidence = verify_audio_import_status(
        session,
        intent_id=receipt["intent_id"],
        intent_digest=receipt["intent_digest"],
        cache=cache,
    )
    # Fresh status evidence performs exactly one full, event-free validation.
    assert "transcript_events" not in evidence
    assert parses == [False]

    # Warm unchanged polls reuse the cached proof without another parse.
    warm = verify_audio_import_status(
        session,
        intent_id=receipt["intent_id"],
        intent_digest=receipt["intent_digest"],
        cache=cache,
    )
    assert warm == evidence
    assert parses == [False]

    # The document proof stays distinct: it revalidates with parsed events
    # instead of consuming the warm generic status cache.
    document = RecordingDocumentStore(tmp_path).load_document(session.name)
    assert any(entry.entry_type == "transcript" for entry in document.entries)
    assert parses[0] is False
    assert parses[-1] is True

    # Unsafe dependencies fail the status evidence and drop the cached proof.
    (session / "transcript.jsonl").chmod(0o640)
    with pytest.raises(RecordingDocumentError):
        verify_audio_import_status(
            session,
            intent_id=receipt["intent_id"],
            intent_digest=receipt["intent_digest"],
            cache=cache,
        )
    (session / "transcript.jsonl").chmod(0o600)
    recovered = verify_audio_import_status(
        session,
        intent_id=receipt["intent_id"],
        intent_digest=receipt["intent_digest"],
        cache=cache,
    )
    assert recovered == evidence
    assert parses[-1] is False


def test_status_cache_rechecks_intent_and_audio_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A warm receipt cannot outlive its intent or source audio identity."""
    import scarecrow.audio_import_receipt as receipt_module
    from scarecrow.recording_audio_import_document import verify_audio_import_status
    from scarecrow.recording_document_io import ImportVerificationCache

    session = seed_import(tmp_path)
    receipt = json.loads((session / "audio_import.json").read_text())
    cache = ImportVerificationCache()
    parses: list[bool] = []
    real_transcript_info = receipt_module._transcript_info

    def counting(fd, bound_receipt, *, include_events):
        parses.append(include_events)
        return real_transcript_info(fd, bound_receipt, include_events=include_events)

    monkeypatch.setattr(receipt_module, "_transcript_info", counting)
    verify_audio_import_status(
        session,
        intent_id=receipt["intent_id"],
        intent_digest=receipt["intent_digest"],
        cache=cache,
    )
    assert parses == [False]

    with pytest.raises(ValueError, match="audio_import_status_identity_mismatch"):
        verify_audio_import_status(
            session,
            intent_id="0" * 36,
            intent_digest=receipt["intent_digest"],
            cache=cache,
        )
    with pytest.raises(ValueError):
        verify_audio_import_status(
            session,
            intent_id=receipt["intent_id"],
            intent_digest="0" * 64,
            cache=cache,
        )
    assert parses == [False]

    verify_audio_import_status(
        session,
        intent_id=receipt["intent_id"],
        intent_digest=receipt["intent_digest"],
        cache=cache,
    )
    assert parses == [False, False]

    audio_path = session / "audio_sys.wav"
    original_audio = audio_path.read_bytes()
    changed_audio = bytearray(original_audio)
    changed_audio[-1] ^= 1
    audio_path.write_bytes(changed_audio)
    audio_path.chmod(0o600)
    with pytest.raises(ValueError):
        verify_audio_import_status(
            session,
            intent_id=receipt["intent_id"],
            intent_digest=receipt["intent_digest"],
            cache=cache,
        )
    assert parses[-1] is False
    assert parses == [False, False]

    audio_path.write_bytes(original_audio)
    audio_path.chmod(0o600)
    verified = verify_audio_import_status(
        session,
        intent_id=receipt["intent_id"],
        intent_digest=receipt["intent_digest"],
        cache=cache,
    )
    assert verified["audio_sha256"] == receipt["audio_sha256"]
    assert parses == [False, False, False]


def test_status_proof_ignores_unrelated_atomic_sidecar_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Postprocessing sidecars do not invalidate unchanged import assets."""
    import scarecrow.audio_import_receipt as receipt_module
    import scarecrow.recording_audio_import_document as import_document
    from scarecrow.atomic_io import atomic_write_bytes
    from scarecrow.recording_audio_import_document import verify_audio_import_status

    session = seed_import(tmp_path)
    receipt = json.loads((session / "audio_import.json").read_text())
    parses: list[bool] = []
    identity_calls = 0
    real_transcript_info = receipt_module._transcript_info
    real_dependency_identity = import_document._dependency_identity

    def counting_transcript_info(fd, bound_receipt, *, include_events):
        parses.append(include_events)
        return real_transcript_info(fd, bound_receipt, include_events=include_events)

    def add_sidecar_between_proofs(
        directory, *, include_receipt=True, stable_directory=False
    ):
        nonlocal identity_calls
        identity = real_dependency_identity(
            directory,
            include_receipt=include_receipt,
            stable_directory=stable_directory,
        )
        identity_calls += 1
        if identity_calls == 1:
            atomic_write_bytes(directory / "unrelated-state.json", b"{}", mode=0o600)
        return identity

    monkeypatch.setattr(receipt_module, "_transcript_info", counting_transcript_info)
    monkeypatch.setattr(
        import_document, "_dependency_identity", add_sidecar_between_proofs
    )
    proof = verify_audio_import_status(
        session,
        intent_id=receipt["intent_id"],
        intent_digest=receipt["intent_digest"],
    )
    assert proof["recording_id"] == session.name
    assert identity_calls == 2
    assert parses == [False]
