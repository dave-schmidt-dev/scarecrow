"""Synthetic-only provenance and corrected-passage qualification tests."""

from __future__ import annotations

import json

import pytest

from scarecrow.managed_voice_evidence import ManagedVoiceEvidenceError
from scarecrow.recording_document import DocumentConflictError
from scarecrow.recording_voice_assignments import assign_voice
from scarecrow.session_layout import ARCHIVE_SPANS, ARCHIVE_TURN_SPANS
from tests._managed_voice_evidence_fixture import seed_voice_evidence_recording


def test_candidate_slot_preserves_only_enrollable_clip_with_duplicate_recording():
    from scarecrow.managed_voice_evidence_people import _candidate_slot

    rows = [
        {"recording_id": "repeated-recording", "can_enroll": False},
        {"recording_id": "repeated-recording", "can_enroll": False},
        *(
            {"recording_id": f"recording-{index}", "can_enroll": False}
            for index in range(22)
        ),
    ]

    keep_long, long_slot = _candidate_slot(
        rows, "repeated-recording", 24, can_enroll=True
    )
    assert keep_long and long_slot is not None
    rows[long_slot] = {"recording_id": "repeated-recording", "can_enroll": True}

    keep_short, short_slot = _candidate_slot(
        rows, "new-recording", 24, can_enroll=False
    )
    assert keep_short and short_slot is not None
    rows[short_slot] = {"recording_id": "new-recording", "can_enroll": False}

    assert len(rows) == 24
    assert len({row["recording_id"] for row in rows}) == 24
    assert sum(row["can_enroll"] for row in rows) == 1
    assert any(row["recording_id"] == "repeated-recording" for row in rows)


@pytest.mark.parametrize("incoming_can_enroll", [False, True])
def test_candidate_slot_uses_duplicate_eligible_slot_for_new_recording(
    incoming_can_enroll,
):
    from scarecrow.managed_voice_evidence_people import _candidate_slot

    rows = [
        {"recording_id": "repeated-recording", "can_enroll": True},
        {"recording_id": "repeated-recording", "can_enroll": True},
        *(
            {"recording_id": f"recording-{index}", "can_enroll": True}
            for index in range(22)
        ),
    ]

    keep, slot = _candidate_slot(
        rows, "new-recording", 24, can_enroll=incoming_can_enroll
    )

    assert keep and slot is not None
    rows[slot] = {
        "recording_id": "new-recording",
        "can_enroll": incoming_can_enroll,
    }
    assert len({row["recording_id"] for row in rows}) == 24
    assert any(row["can_enroll"] for row in rows)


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


def _other_person(tmp_path, name: str = "Other Person") -> str:
    from scarecrow.speaker_identities import get_identity_store

    return get_identity_store(tmp_path).create_person(name)


def test_person_evidence_uses_explicit_bindings_not_display_names(tmp_path):
    store, evidence, target, enrollment_id, enrollment_entry = (
        seed_voice_evidence_recording(
            tmp_path,
            recording_id="synthetic-enrollment",
            speaker_name="Someone Else",
            passage_text="First synthetic enrollment turn",
            title="Weekly planning",
            date="2026-05-12",
        )
    )
    _bind(store, evidence, target, enrollment_id, enrollment_entry)

    _store, _evidence, _target, same_id, same_entry = seed_voice_evidence_recording(
        tmp_path,
        recording_id="synthetic-same",
        person_id=target,
        speaker_name="A Completely Different Name",
        passage_text="Second synthetic same-speaker turn",
        title="Follow-up call",
        date="2026-05-13",
        seed=1,
    )
    _bind(store, evidence, target, same_id, same_entry)
    other = _other_person(tmp_path)
    _store, _evidence, _target, different_id, different_entry = (
        seed_voice_evidence_recording(
            tmp_path,
            recording_id="synthetic-different",
            person_id=other,
            speaker_name="Target Person",
            passage_text="Synthetic different-speaker turn",
            title="Separate interview",
            date="2026-05-14",
            tone_hz=880.0,
            seed=2,
        )
    )
    _bind(store, evidence, other, different_id, different_entry)

    result = evidence.person_evidence(target)
    assert result["schema"] == "managed_person_evidence_v1"
    assert result["person_id"] == target
    assert result["truncated"] is False
    assert result["scanned_recordings"] == 3
    assert {row["recording_id"] for row in result["same_speaker"]} == {
        "synthetic-enrollment",
        "synthetic-same",
    }
    assert [row["recording_id"] for row in result["different_speaker"]] == [
        "synthetic-different"
    ]
    assert result["different_speaker"][0]["person_id"] == other
    assert result["different_speaker"][0]["person_name"] == "Other Person"
    assert (
        result["different_speaker"][0]["excerpt"] == "Synthetic different-speaker turn"
    )
    planning = next(
        row
        for row in result["same_speaker"]
        if row["recording_id"] == "synthetic-enrollment"
    )
    assert planning["recording_title"] == "Weekly planning"
    assert planning["recording_date"] == "2026-05-12"
    assert planning["start_seconds"] == 0.0
    assert planning["end_seconds"] == 10.0
    assert planning["duration_seconds"] == 10.0
    assert result["missing"] == []
    assert result["unlinked"] == []


def test_person_evidence_eligibility_uses_exact_audio_frames_at_ten_seconds(tmp_path):
    store, evidence, target, short_id, short_entry = seed_voice_evidence_recording(
        tmp_path,
        recording_id="synthetic-just-under-ten-seconds",
        person_id=None,
        frame_count=159999,
        seed=1,
    )
    _bind(store, evidence, target, short_id, short_entry)

    _store, _evidence, _person, exact_id, exact_entry = seed_voice_evidence_recording(
        tmp_path,
        recording_id="synthetic-exactly-ten-seconds",
        person_id=target,
        frame_count=160000,
        seed=2,
    )
    _bind(store, evidence, target, exact_id, exact_entry)

    result = evidence.person_evidence(target)
    candidates = {row["recording_id"]: row for row in result["same_speaker"]}

    assert candidates[short_id]["duration_seconds"] == 10.0
    assert candidates[short_id]["can_enroll"] is False
    assert candidates[exact_id]["duration_seconds"] == 10.0
    assert candidates[exact_id]["can_enroll"] is True


def test_person_evidence_keeps_enrollment_ready_turn_after_recent_results_fill(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    import scarecrow.managed_voice_evidence_people as people
    from scarecrow.managed_voice_evidence import ManagedVoiceEvidence
    from scarecrow.recording_document_store import RecordingDocumentStore
    from scarecrow.speaker_identities import get_identity_store

    target = get_identity_store(tmp_path).create_person("Target Person")
    other = get_identity_store(tmp_path).create_person("Other Person")
    store = RecordingDocumentStore(tmp_path)
    evidence = ManagedVoiceEvidence(store)
    recording_ids = [f"synthetic-recording-{index:03}" for index in range(79)]
    documents = {}
    for index, recording_id in enumerate(recording_ids):
        folder = tmp_path / recording_id
        folder.mkdir()
        (folder / "transcript.jsonl").write_text("", encoding="utf-8")
        if index >= 55:
            person_id = target
        elif index >= 31:
            person_id = other
        elif index >= 1:
            person_id = None
        else:
            person_id = target

        entry_id = "line_0"
        source_hash = f"{index + 1:064x}"
        run_id = f"run-{index}"
        segment_id = f"segment-{index}"
        cluster_label = "SPEAKER_00"
        entry = SimpleNamespace(
            entry_type="transcript",
            is_deleted=False,
            source="sys",
            entry_id=entry_id,
            line_index=0,
            run_id=run_id,
            segment_id=segment_id,
            cluster_label=cluster_label,
            text=f"Synthetic passage {index}",
        )
        document = SimpleNamespace(
            has_conflict=False,
            is_read_only=False,
            correction_state_available=True,
            revision=1,
            source_sha256=source_hash,
            entries=[entry],
            feature_metadata={},
            entry_voice_overrides={
                entry_id: {
                    "provenance": "human",
                    "confirm_whole_entry": True,
                    "entry_id": entry_id,
                    "source_sha256": source_hash,
                    "source": "sys",
                    "run_id": run_id,
                    "segment_id": segment_id,
                    "cluster_label": cluster_label,
                    "name": "Synthetic speaker",
                    "library_person_id": person_id,
                    "remember": True,
                }
            },
        )
        documents[recording_id] = document

    monkeypatch.setattr(people, "_recording_names", lambda _root: recording_ids)
    monkeypatch.setattr(store, "load_document", documents.__getitem__)

    def geometry(_store, recording_id, _document, _entry, _checks):
        eligible = recording_id == recording_ids[0]
        duration = 10.0 if eligible else 9.0
        return {
            "start_seconds": 0.0,
            "end_seconds": duration,
            "duration_seconds": duration,
            "can_enroll": eligible,
        }, None

    monkeypatch.setattr(people, "_geometry", geometry)

    result = evidence.person_evidence(target)

    assert result["scanned_recordings"] == 79
    assert len(result["same_speaker"]) == 24
    assert result["same_speaker"][-1]["recording_id"] == recording_ids[0]
    assert result["same_speaker"][-1]["can_enroll"] is True
    assert len(result["different_speaker"]) == 24
    assert len(result["unlinked"]) == 30


def test_person_evidence_explains_missing_and_unlinked_turns(tmp_path):
    store, evidence, target, recording_id, entry_id = seed_voice_evidence_recording(
        tmp_path, recording_id="synthetic-only", title="Only recording"
    )
    result = evidence.person_evidence(target)
    assert result["same_speaker"] == []
    assert result["missing"] == ["no_linked_turns", "no_different_speaker_turns"]
    unlinked = result["unlinked"]
    assert len(unlinked) == 1
    assert unlinked[0]["person_id"] is None
    assert unlinked[0]["person_name"] is None
    assert result["unusable"] == []

    _bind(store, evidence, target, recording_id, entry_id)
    result = evidence.person_evidence(target)
    assert len(result["same_speaker"]) == 1
    assert result["unlinked"] == []
    assert "no_second_linked_recording" in result["missing"]
    assert "no_different_speaker_turns" in result["missing"]


def test_person_evidence_reports_unusable_linked_audio_instead_of_inventing_rows(
    tmp_path,
):
    store, evidence, target, recording_id, entry_id = seed_voice_evidence_recording(
        tmp_path, recording_id="synthetic-legacy-evidence"
    )
    _bind(store, evidence, target, recording_id, entry_id)
    ARCHIVE_SPANS.at(tmp_path / recording_id).unlink()
    ARCHIVE_TURN_SPANS.at(tmp_path / recording_id).unlink()

    result = evidence.person_evidence(target)
    assert result["same_speaker"] == []
    assert result["unusable"][0]["person_id"] == target
    assert result["unusable"][0]["reason"] == "audio_unavailable"
    assert "no_usable_linked_turns" in result["missing"]
    assert "some_recordings_unreadable" not in result["missing"]


def test_person_evidence_keeps_passage_alternatives_and_recording_diversity(
    tmp_path, monkeypatch
):
    from dataclasses import replace

    import scarecrow.managed_voice_evidence_people as people

    store, evidence, target, many_id, many_entry = seed_voice_evidence_recording(
        tmp_path, recording_id="2026-05-03_many"
    )
    _bind(store, evidence, target, many_id, many_entry)
    _store, _evidence, _target, second_id, second_entry = seed_voice_evidence_recording(
        tmp_path,
        recording_id="2026-05-02_second",
        person_id=target,
        seed=4,
    )
    _bind(store, evidence, target, second_id, second_entry)
    other = _other_person(tmp_path)
    _store, _evidence, _target, different_id, different_entry = (
        seed_voice_evidence_recording(
            tmp_path,
            recording_id="2026-05-01_different",
            person_id=other,
            seed=5,
        )
    )
    _bind(store, evidence, other, different_id, different_entry)
    unlinked_many_id = "2026-04-02_unlinked-many"
    seed_voice_evidence_recording(
        tmp_path, recording_id=unlinked_many_id, person_id=target, seed=6
    )
    unlinked_other_id = "2026-04-01_unlinked-other"
    seed_voice_evidence_recording(
        tmp_path, recording_id=unlinked_other_id, person_id=target, seed=7
    )

    original_load = store.load_document
    geometry_calls = []
    expanded = {
        many_id: (24, target),
        unlinked_many_id: (3, None),
        unlinked_other_id: (1, None),
    }

    def load_document(recording_id):
        document = original_load(recording_id)
        if recording_id in expanded:
            count, binding = expanded[recording_id]
            base = document.entries[0]
            decision = document.entry_voice_overrides[base.entry_id]
            entries = []
            overrides = {}
            for line_index in range(count):
                entry_id = f"line_{line_index}"
                entry = replace(
                    base,
                    entry_id=entry_id,
                    line_index=line_index,
                    segment_id=f"segment-{line_index}",
                    text=f"synthetic passage {recording_id} {line_index}",
                )
                entries.append(entry)
                overrides[entry_id] = {
                    **decision,
                    "entry_id": entry_id,
                    "segment_id": entry.segment_id,
                    "library_person_id": binding,
                    "remember": True,
                }
            document.entries = entries
            document.entry_voice_overrides = overrides
        return document

    def geometry(_store, recording_id, _document, _entry, _checks):
        geometry_calls.append(recording_id)
        return (
            {
                "start_seconds": 0.0,
                "end_seconds": 10.0,
                "duration_seconds": 10.0,
                "can_enroll": True,
            },
            None,
        )

    monkeypatch.setattr(store, "load_document", load_document)
    monkeypatch.setattr(people, "_geometry", geometry)
    result = evidence.person_evidence(target)
    assert result["truncated"] is False
    assert len(result["same_speaker"]) == 24
    same_counts = {}
    for row in result["same_speaker"]:
        same_counts[row["recording_id"]] = same_counts.get(row["recording_id"], 0) + 1
    assert same_counts == {many_id: 23, second_id: 1}
    assert (
        len({(row["recording_id"], row["entry_id"]) for row in result["same_speaker"]})
        == 24
    )
    assert [row["recording_id"] for row in result["different_speaker"]] == [
        different_id
    ]
    assert [row["recording_id"] for row in result["unlinked"]] == [
        unlinked_many_id,
        unlinked_many_id,
        unlinked_many_id,
        unlinked_other_id,
    ]
    assert (
        len({(row["recording_id"], row["entry_id"]) for row in result["unlinked"]}) == 4
    )
    assert result["missing"] == []
    assert len(geometry_calls) == 30


def test_person_evidence_reuses_seek_projector_for_recording(tmp_path, monkeypatch):
    from dataclasses import replace

    import scarecrow.managed_voice_evidence_people as people

    store, evidence, target, recording_id, entry_id = seed_voice_evidence_recording(
        tmp_path
    )
    _bind(store, evidence, target, recording_id, entry_id)
    original_load = store.load_document
    constructions = []
    projected_entries = []

    def load_document(candidate_id):
        document = original_load(candidate_id)
        if candidate_id == recording_id:
            base = document.entries[0]
            decision = document.entry_voice_overrides[base.entry_id]
            document.entries = []
            document.entry_voice_overrides = {}
            for line_index in range(4):
                candidate_id = f"line_{line_index}"
                entry = replace(
                    base,
                    entry_id=candidate_id,
                    line_index=line_index,
                    segment_id=f"segment-{line_index}",
                    text=f"synthetic turn {line_index}",
                )
                document.entries.append(entry)
                document.entry_voice_overrides[candidate_id] = {
                    **decision,
                    "entry_id": candidate_id,
                    "segment_id": entry.segment_id,
                }
        return document

    class CountingProjector:
        def __init__(self, _session, candidate_id, _source_sha256):
            constructions.append(candidate_id)
            self._import_receipt = {}
            self._import_reason = None

        def for_entry(self, entry):
            projected_entries.append(entry["entry_id"])
            return {
                "audio_seek": {
                    "status": "seekable",
                    "source": "sys",
                    "ranges": [
                        {
                            "source": "sys",
                            "start_frame": 0,
                            "end_frame": 160000,
                            "sample_rate": 16000,
                        }
                    ],
                }
            }

    monkeypatch.setattr(store, "load_document", load_document)
    monkeypatch.setattr(people, "RecordingAudioSeekProjector", CountingProjector)
    result = evidence.person_evidence(target)
    assert len(result["same_speaker"]) == 4
    assert constructions == [recording_id]
    assert projected_entries == [f"line_{index}" for index in range(4)]


def test_person_evidence_finds_a_recording_beyond_200(tmp_path, monkeypatch):
    from scarecrow.recording_document import RecordingDocument

    store, evidence, target, recording_id, entry_id = seed_voice_evidence_recording(
        tmp_path, recording_id="2026-05-01_000"
    )
    _bind(store, evidence, target, recording_id, entry_id)
    for index in range(1, 201):
        session = tmp_path / f"2026-05-01_{index:03d}"
        session.mkdir()
        (session / "transcript.jsonl").touch()

    original_load = store.load_document

    def load_document(candidate_id):
        if candidate_id == recording_id:
            return original_load(candidate_id)
        return RecordingDocument(session_id=candidate_id, source_sha256="f" * 64)

    monkeypatch.setattr(store, "load_document", load_document)
    result = evidence.person_evidence(target)
    assert result["scanned_recordings"] == 201
    assert result["truncated"] is False
    assert [row["recording_id"] for row in result["same_speaker"]] == [recording_id]
    assert "no_second_linked_recording" in result["missing"]
    assert "scan_truncated" not in result["missing"]


def test_person_evidence_marks_the_final_omitted_recording_truncated(
    tmp_path, monkeypatch
):
    import scarecrow.managed_voice_evidence_people as people
    from scarecrow.recording_document import RecordingDocument

    monkeypatch.setattr(people, "_MAX_SAME_SPEAKER", 1)
    monkeypatch.setattr(people, "_MAX_DIFFERENT_SPEAKER", 1)
    monkeypatch.setattr(people, "_MAX_UNLINKED", 1)
    store, evidence, target, same_id, same_entry = seed_voice_evidence_recording(
        tmp_path, recording_id="2026-05-04_same"
    )
    _bind(store, evidence, target, same_id, same_entry)
    other = _other_person(tmp_path)
    _store, _evidence, _target, different_id, different_entry = (
        seed_voice_evidence_recording(
            tmp_path,
            recording_id="2026-05-03_different",
            person_id=other,
        )
    )
    _bind(store, evidence, other, different_id, different_entry)
    seed_voice_evidence_recording(
        tmp_path, recording_id="2026-05-02_unlinked", person_id=target
    )
    omitted_id = "2026-05-01_omitted"
    omitted = tmp_path / omitted_id
    omitted.mkdir()
    (omitted / "transcript.jsonl").touch()

    original_load = store.load_document
    loaded = []

    def load_document(recording_id):
        loaded.append(recording_id)
        if recording_id == omitted_id:
            return RecordingDocument(session_id=recording_id, source_sha256="f" * 64)
        return original_load(recording_id)

    monkeypatch.setattr(store, "load_document", load_document)
    result = evidence.person_evidence(target)
    assert result["scanned_recordings"] == 3
    assert loaded == [same_id, different_id, "2026-05-02_unlinked"]
    assert result["truncated"] is True
    assert "scan_truncated" in result["missing"]


def test_person_evidence_keeps_overlapping_speech_out_of_selection_lists(tmp_path):
    _store, evidence, target, _recording, _entry = seed_voice_evidence_recording(
        tmp_path, recording_id="synthetic-overlap", overlap=True
    )
    result = evidence.person_evidence(target)
    assert result["same_speaker"] == []
    assert result["unlinked"] == []
    assert result["unusable"][0]["reason"] == "overlap_unverified"


def test_person_evidence_requires_a_saved_person(tmp_path):
    _store, evidence, _target, _recording, _entry = seed_voice_evidence_recording(
        tmp_path
    )
    with pytest.raises(ManagedVoiceEvidenceError, match="saved person"):
        evidence.person_evidence("missing-person")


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
