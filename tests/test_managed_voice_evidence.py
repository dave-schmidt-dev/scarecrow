"""Synthetic-only provenance and corrected-passage qualification tests."""

from __future__ import annotations

import json

import pytest

from scarecrow.managed_voice_evidence import ManagedVoiceEvidenceError
from scarecrow.recording_document import DocumentConflictError
from scarecrow.recording_voice_assignments import assign_voice
from scarecrow.session_layout import ARCHIVE_SPANS, ARCHIVE_TURN_SPANS
from tests._managed_voice_evidence_fixture import seed_voice_evidence_recording


def _bind(store, evidence, person_id, recording_id, entry_id):
    document = store.load_document(recording_id)
    return evidence.bind_passage(
        recording_id,
        entry_id,
        person_id,
        expected_revision=document.revision,
        confirmed=True,
    )


def test_explicit_person_binding_produces_exact_path_free_source_evidence(tmp_path):
    store, evidence, person_id, recording_id, entry_id = seed_voice_evidence_recording(
        tmp_path
    )
    before = evidence.passages(recording_id)
    assert before["revision"] == store.load_document(recording_id).revision
    assert before["passages"][0]["status"] == "needs_person_binding"
    assert before["passages"][0]["entry_id"] == entry_id

    bound = _bind(store, evidence, person_id, recording_id, entry_id)
    assert bound["bound"] is True
    assert bound["person_id"] == person_id
    assert bound["revision"] == store.load_document(recording_id).revision

    resolved = evidence.resolve(recording_id, entry_id)
    assert resolved.library_person_id == person_id
    assert resolved.remember and resolved.human_confirmed
    assert resolved.overlap_status == "no_overlap"
    assert resolved.source == resolved.channel == "sys"
    assert resolved.frame_count == 160000
    assert resolved.canonical_pcm.metadata.source_start_frame == 0
    assert resolved.canonical_pcm.metadata.frame_count == 160000
    assert resolved.speaker_corrected_from == "SPEAKER_00"
    locator = resolved.locator
    assert locator["source_audio_sha256"]
    assert locator["turn_audio_map_digest"]
    assert locator["evidence_digest"] == resolved.evidence_digest
    assert not any("path" in key for key in locator)
    assert "synthetic corrected passage" not in json.dumps(locator)
    assert evidence.resolve_locator(locator) == resolved

    with evidence.lock_locators([locator]) as current:
        assert current[(recording_id, entry_id)].canonical_pcm == resolved.canonical_pcm


def test_binding_requires_current_revision_confirmation_and_saved_person(tmp_path):
    store, evidence, person_id, recording_id, entry_id = seed_voice_evidence_recording(
        tmp_path
    )
    document = store.load_document(recording_id)
    with pytest.raises(ManagedVoiceEvidenceError, match="confirmation"):
        evidence.bind_passage(
            recording_id,
            entry_id,
            person_id,
            document.revision,
            confirmed=False,
        )
    with pytest.raises(ManagedVoiceEvidenceError, match="saved person"):
        evidence.bind_passage(
            recording_id,
            entry_id,
            "missing-person",
            document.revision,
            confirmed=True,
        )
    with pytest.raises(DocumentConflictError, match=r"changed|stale"):
        evidence.bind_passage(
            recording_id,
            entry_id,
            person_id,
            document.revision + 1,
            confirmed=True,
        )


@pytest.mark.parametrize(
    ("variation", "message"),
    [
        ({"overlap": True}, "overlaps"),
        ({"missing_clock": True}, "seekable|qualified|clock|source span"),
        ({"multi_range": True}, "ambiguous|split across ranges"),
    ],
)
def test_overlap_unknown_clock_and_multirange_sources_are_refused(
    tmp_path, variation, message
):
    store, evidence, person_id, recording_id, entry_id = seed_voice_evidence_recording(
        tmp_path, **variation
    )
    with pytest.raises(ManagedVoiceEvidenceError, match=message):
        _bind(store, evidence, person_id, recording_id, entry_id)


def test_legacy_recording_and_symlink_audio_do_not_qualify(tmp_path):
    store, evidence, person_id, recording_id, entry_id = seed_voice_evidence_recording(
        tmp_path
    )
    _bind(store, evidence, person_id, recording_id, entry_id)
    session = tmp_path / recording_id
    audio_path = session / "audio_sys.wav"
    audio_path.unlink()
    audio_path.symlink_to(tmp_path / "elsewhere.wav")
    with pytest.raises(ManagedVoiceEvidenceError):
        evidence.resolve(recording_id, entry_id)

    legacy_root = tmp_path / "legacy"
    legacy_store, legacy_evidence, _person, legacy_id, legacy_entry = (
        seed_voice_evidence_recording(legacy_root)
    )
    legacy_session = legacy_root / legacy_id
    ARCHIVE_SPANS.at(legacy_session).unlink()
    ARCHIVE_TURN_SPANS.at(legacy_session).unlink()
    with pytest.raises(ManagedVoiceEvidenceError):
        _bind(legacy_store, legacy_evidence, _person, legacy_id, legacy_entry)


def test_locator_rejects_paths_and_stale_documents(tmp_path):
    store, evidence, person_id, recording_id, entry_id = seed_voice_evidence_recording(
        tmp_path
    )
    _bind(store, evidence, person_id, recording_id, entry_id)
    resolved = evidence.resolve(recording_id, entry_id)
    unsafe = resolved.locator
    unsafe["path"] = "/private/secret.wav"
    with pytest.raises(ManagedVoiceEvidenceError, match="locator"):
        evidence.resolve_locator(unsafe)

    locator = resolved.locator
    entry = store.load_document(recording_id).entries[0]
    document = store.load_document(recording_id)
    assign_voice(
        store,
        recording_id,
        run_id=entry.run_id,
        segment_id=entry.segment_id,
        source=entry.source,
        cluster_label=entry.cluster_label,
        name="Speaker B",
        expected_revision=document.revision,
        expected_source_sha256=document.source_sha256,
        mutation_id="synthetic-correction-change",
        remember=True,
        entry_id=entry_id,
        confirm_whole_entry=True,
        library_person_id=person_id,
    )
    with pytest.raises(DocumentConflictError, match=r"stale|changed"):
        evidence.resolve_locator(locator)
