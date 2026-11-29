"""Admission OFF and conservative origin quarantine are causal consumer gates."""

import numpy as np

from scarecrow.recording_document_projection import reference_quarantined
from scarecrow.recording_voice_assignments import admission_allowed
from scarecrow.speaker_library import SpeakerLibrary


def test_remember_off_applies_to_known_decisions_and_guesses():
    assert admission_allowed(confirmed=True)
    assert not admission_allowed(confirmed=True, remember=False)
    assert not admission_allowed(confirmed=True, confirmation_remember=False)
    assert not admission_allowed(confirmed=False)
    assert not admission_allowed(confirmed=True, guessed=True)


def test_ambiguous_and_exact_corrected_origins_quarantine_without_deletion():
    origin = {
        "recording_id": "recording",
        "run_id": "run",
        "segment_id": "1",
        "source": "sys",
        "cluster_label": "SPEAKER_00",
    }
    assert reference_quarantined({"meta": {"session": "recording"}}, [origin])
    assert reference_quarantined({"meta": origin}, [origin])
    assert not reference_quarantined(
        {"meta": {**origin, "run_id": "different"}}, [origin]
    )
    assert not reference_quarantined({"meta": {"session": "other"}}, [origin])


def test_matching_filters_corrected_reference_without_guessing_owner(tmp_path):
    library = SpeakerLibrary.load(tmp_path / "synthetic-library.json")
    embedding = np.zeros(256)
    embedding[0] = 1
    library._speakers = {
        "Old": [
            {
                "sample_id": "old",
                "embedding": embedding.tolist(),
                "meta": {"session": "recording"},
            }
        ]
    }
    before = repr(library._speakers)
    assert library.match(embedding)
    assert not library.match(
        embedding, corrected_origins=[{"recording_id": "recording"}]
    )
    assert repr(library._speakers) == before


def test_calibration_and_rebuild_share_scoped_mapping_and_remember(tmp_path):
    import json

    from scarecrow.recording_document_store import RecordingDocumentStore
    from scarecrow.speaker_bootstrap.calibration_collect import (
        collect_labeled_embeddings,
    )

    session = tmp_path / "synthetic"
    session.mkdir()
    event = {
        "type": "transcript",
        "text": "fixture",
        "source": "sys",
        "run_id": "run",
        "segment_id": "1",
        "cluster_label": "A",
        "membership_proven": True,
    }
    (session / "transcript.jsonl").write_text(json.dumps(event) + "\n")
    (session / "speakers_segments.json").write_text(
        json.dumps({"segments": {"1": {"A": "Legacy"}}})
    )
    embedding = np.zeros(256)
    embedding[0] = 1
    (session / "embeddings_sys.json").write_text(
        json.dumps(
            {"labels": ["A"], "embeddings": [embedding.tolist()], "run_id": "run"}
        )
    )
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document("synthetic")
    for revision, remember in enumerate((True, False)):
        store.recording_voice_assign(
            "synthetic",
            run_id="run",
            segment_id="1",
            source="sys",
            cluster_label="A",
            name="Human",
            remember=remember,
            expected_revision=revision,
            expected_source_sha256=doc.source_sha256,
            mutation_id=f"remember-{remember}",
        )
        labeled, _ = collect_labeled_embeddings(tmp_path)
        assert [row[3] for row in labeled] == (["Human"] if remember else [])
        projection = store.snapshot_for_job("synthetic", revision + 1)
        assert projection["effective_transcript"][0]["speaker"] == "Human"
        assert (
            projection["mapping_digest"]
            == store.recording_voice_read("synthetic")["mapping_digest"]
        )


def test_review_admission_remember_off_blocks_existing_name(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from scarecrow import speaker_review
    from scarecrow.speaker_review_admission import _admit_all

    admitted = []
    fake_library = SimpleNamespace(commit=lambda operation: operation(fake_library))
    context = SimpleNamespace(
        session_dir=tmp_path,
        library=fake_library,
        library_usable=True,
        seg_cluster_info={
            1: {
                "A": {
                    "channel": "sys",
                    "duration_s": 10,
                    "longest_occurrence": (0, 10),
                }
            }
        },
    )
    monkeypatch.setattr(
        speaker_review, "_admit_pair", lambda **kwargs: admitted.append(kwargs)
    )
    _admit_all(context, {(1, "A"): "Known"}, {}, remember=False)
    _admit_all(
        context, {(1, "A"): "Known"}, {}, confirmation_remember={(1, "A"): False}
    )
    assert not admitted
    _admit_all(context, {(1, "A"): "Known"}, {})
    assert admitted[0]["name"] == "Known"
