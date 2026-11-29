"""Synthetic saved speaker range, history, citation and exclusion coverage."""

from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from scarecrow.prior_context.identity import recording_key
from scarecrow.recording_document import (
    DocumentConflictError,
    DocumentCorruptError,
    DocumentValidationError,
)
from scarecrow.recording_document_projection import (
    project_events,
    project_recording_document,
)
from scarecrow.recording_document_split_metadata import (
    HUMAN_SPEAKER_SPLITS_KEY,
    validate_split_metadata,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_effective_snapshot import effective_snapshot_for_document
from scarecrow.recording_speaker_splits import cluster_is_mixed_excluded, split_value
from scarecrow.rich_transcript.evidence import AdmissionEvidence, _validate_ref
from scarecrow.rich_transcript.models import SourceRef
from scarecrow.rich_transcript.source_prompts import prepare_spec, source_rows
from scarecrow.summarizer.requests import canonical


def _seed(tmp_path, *, words=True, membership=True):
    session = tmp_path / "synthetic"
    session.mkdir()
    event = {
        "type": "transcript",
        "text": "😀 Alpha, beta!",
        "source": "sys",
        "elapsed": 1.0,
    }
    if membership:
        event.update(
            run_id="run-1",
            segment_id="1",
            cluster_label="cluster-a",
            membership_proven=True,
        )
    if words:
        event["words"] = [[0.0, 0.2, "😀"], [0.2, 0.7, "Alpha,"], [0.7, 1.1, "beta!"]]
    source = (
        json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode()
    (session / "transcript.jsonl").write_bytes(source)
    (session / "raw.wav").write_bytes(b"synthetic immutable audio")
    (session / "summary.md").write_text("synthetic summary\n", encoding="utf-8")
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document(session.name)
    return store, session, doc, source


def _item(doc, *, at_words=(2,), speakers=("Mira", "Sam")):
    entry = doc.entries[0]
    return {
        "entry_id": entry.entry_id,
        "expected_digest": entry.source_digest,
        "at_words": list(at_words),
        "speakers": list(speakers),
    }


def _save(store, doc, *, items=None, mutation_id="split-1"):
    return store.save_speaker_splits(
        doc.session_id,
        items=[items or _item(doc)],
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id=mutation_id,
    )


def test_saved_ranges_round_trip_project_export_citations_and_undo(tmp_path):
    store, session, doc, source = _seed(tmp_path)
    immutable = {
        name: (session / name).read_bytes()
        for name in ("transcript.jsonl", "raw.wav", "summary.md")
    }
    receipt = _save(store, doc)
    assert receipt.action == "speaker_split" and receipt.revision == 1
    assert _save(store, doc) == receipt  # exact durable intent retry is idempotent

    reopened = RecordingDocumentStore(tmp_path).load_document("synthetic")
    projection = project_recording_document(reopened)
    assert reopened.document_version == projection["document_schema_version"] == 4
    assert [row["text"] for row in projection["effective_transcript"]] == [
        "😀 Alpha,",
        " beta!",
    ]
    assert [row["speaker"] for row in projection["effective_transcript"]] == [
        "Mira",
        "Sam",
    ]
    parts = projection["effective_transcript"]
    assert all("words" not in row for row in parts)
    assert all(row["parent_entry_id"] == doc.entries[0].entry_id for row in parts)
    assert [(row["source_start"], row["source_end"]) for row in parts] == [
        (0, 8),
        (8, len(doc.entries[0].original_text)),
    ]
    assert projection["mixed_exclusions"] == [
        {
            "recording_id": "synthetic",
            "source_sha256": doc.source_sha256,
            "run_id": "run-1",
            "segment_id": "1",
            "source": "sys",
            "cluster_label": "cluster-a",
        }
    ]
    assert cluster_is_mixed_excluded(session, "run-1", "1", "sys", "cluster-a")
    assert not cluster_is_mixed_excluded(session, "other-run", "1", "sys", "cluster-a")

    raw_event = json.loads(source)
    raw_event["_source_entry_digest"] = doc.entries[0].source_digest
    events = project_events([raw_event], projection)
    assert [row["_source_range"] for row in events] == [
        {"start": part["source_start"], "end": part["source_end"]} for part in parts
    ]
    assert all(row["_human_voice_override"] for row in events)
    assert all("words" not in row for row in events)
    spec = prepare_spec(
        projection,
        events,
        [{"system": "synthetic", "user": "source"}],
        template=None,
        enabled=True,
        sizes={"context_budget": 4096, "output_budget": 256, "chars_per_token": 4},
    )
    assert spec["mode"] == "structured_current_v1"
    rows = source_rows(spec, projection)
    assert [row["text"] for row in rows] == ["😀 Alpha,", " beta!"]
    assert all(row["projection"] == "original" for row in rows)
    snapshot = effective_snapshot_for_document(reopened, session).to_dict()
    value = {
        "recording_id": "synthetic",
        "expected_revision": snapshot["revision"],
        "snapshot": snapshot,
        "events": events,
    }
    evidence = AdmissionEvidence.from_admission(
        recording_key(session), canonical(value)
    )
    admitted = evidence._source_entries()
    assert set(admitted) == {doc.entries[0].entry_id}
    for row in spec["sources"]:
        ref = SourceRef(
            input=evidence.identity,
            entry_id=row["entry_id"],
            projection="original",
            start=row["start"],
            end=row["end"],
            quote=doc.entries[0].original_text[row["start"] : row["end"]],
            provenance="original",
        )
        _validate_ref(ref, evidence, admitted)

    for name, raw in immutable.items():
        assert (session / name).read_bytes() == raw
    assert (session / "transcript.jsonl").read_bytes() == source

    store.undo(
        "synthetic",
        mutation_id="undo-split",
        expected_revision=1,
        expected_source_sha256=doc.source_sha256,
    )
    undone = RecordingDocumentStore(tmp_path).load_document("synthetic")
    assert undone.document_version == 4  # schema never downgrades after an Undo
    assert [
        row["text"]
        for row in project_recording_document(undone)["effective_transcript"]
    ] == ["😀 Alpha, beta!"]
    undone_feature = undone.feature_metadata[HUMAN_SPEAKER_SPLITS_KEY]["value"]
    assert undone_feature["splits"] == {}
    assert len(undone_feature["mixed_exclusions"]) == 1
    assert cluster_is_mixed_excluded(session, "run-1", "1", "sys", "cluster-a")
    assert (session / "transcript.jsonl").read_bytes() == source


def test_compaction_reopen_and_undo_preserve_saved_split(tmp_path, monkeypatch):
    store, session, doc, source = _seed(tmp_path)
    _save(store, doc)
    monkeypatch.setattr("scarecrow.recording_document_history.MAX_HISTORY_ENTRIES", 1)
    current = store.load_document("synthetic")
    store.apply_edits(
        "synthetic",
        edits=[{"entry_id": "unrelated-note", "entry_type": "note", "text": "note"}],
        mutation_id="compact-after-split",
        expected_revision=current.revision,
        expected_source_sha256=current.source_sha256,
    )

    reopened = RecordingDocumentStore(tmp_path).load_document("synthetic")
    assert reopened.document_version == 4
    assert reopened.base_revision == 1
    assert HUMAN_SPEAKER_SPLITS_KEY in reopened.history_checkpoint
    assert [
        row["text"]
        for row in project_recording_document(reopened)["effective_transcript"]
    ] == [
        "😀 Alpha,",
        " beta!",
    ]
    store.undo(
        "synthetic",
        mutation_id="undo-after-compaction",
        expected_revision=reopened.revision,
        target_revision=1,
        expected_source_sha256=doc.source_sha256,
    )
    final = RecordingDocumentStore(tmp_path).load_document("synthetic")
    assert final.document_version == 4
    assert [
        row["text"] for row in project_recording_document(final)["effective_transcript"]
    ] == [
        "😀 Alpha,",
        " beta!",
    ]
    assert (session / "transcript.jsonl").read_bytes() == source


def test_text_only_range_split_uses_same_tokenizer_and_rejects_bad_boundaries(tmp_path):
    store, _session, doc, _source = _seed(tmp_path, words=False, membership=True)
    _save(store, doc)
    reopened = store.load_document("synthetic")
    assert reopened.entries[0].words is None
    assert [
        row["text"].strip()
        for row in project_recording_document(reopened)["effective_transcript"]
    ] == [
        "😀 Alpha,",
        "beta!",
    ]
    current = reopened
    with pytest.raises(DocumentValidationError):
        store.save_speaker_splits(
            "synthetic",
            items=[_item(current, at_words=(0,), speakers=("Mira", "Sam"))],
            expected_revision=current.revision,
            expected_source_sha256=current.source_sha256,
            mutation_id="bad-boundary",
        )
    assert store.load_document("synthetic").revision == 1


def test_saved_single_entry_assignment_projects_one_named_part(tmp_path):
    store, _session, doc, _source = _seed(tmp_path, words=False)
    receipt = _save(
        store,
        doc,
        items=_item(doc, at_words=(), speakers=("Mira",)),
        mutation_id="single-entry-assignment",
    )
    assert receipt.action == "speaker_split" and receipt.revision == 1
    rows = project_recording_document(store.load_document(doc.session_id))[
        "effective_transcript"
    ]
    assert len(rows) == 1
    assert rows[0]["text"] == doc.entries[0].original_text
    assert rows[0]["speaker"] == "Mira"
    assert rows[0]["parent_entry_id"] == doc.entries[0].entry_id


def test_split_can_assign_two_people_across_separate_existing_entries(tmp_path):
    session = tmp_path / "synthetic"
    session.mkdir()
    events = [
        {
            "type": "transcript",
            "text": text,
            "source": "sys",
            "run_id": "run-1",
            "segment_id": "1",
            "cluster_label": "cluster-a",
            "membership_proven": True,
        }
        for text in ("First sentence.", "Second sentence.")
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document(session.name)
    store.save_speaker_splits(
        session.name,
        items=[
            {
                "entry_id": entry.entry_id,
                "expected_digest": entry.source_digest,
                "at_words": [],
                "speakers": [speaker],
            }
            for entry, speaker in zip(doc.entries, ("Mira", "Sam"), strict=True)
        ],
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="two-parent-split",
    )
    rows = project_recording_document(store.load_document(session.name))[
        "effective_transcript"
    ]
    assert [row["text"] for row in rows] == ["First sentence.", "Second sentence."]
    assert [row["speaker"] for row in rows] == ["Mira", "Sam"]
    assert (
        len(
            project_recording_document(store.load_document(session.name))[
                "mixed_exclusions"
            ]
        )
        == 1
    )


def test_unproven_cluster_membership_cannot_persist_a_split(tmp_path):
    store, _session, doc, _source = _seed(tmp_path, membership=False)
    with pytest.raises(DocumentConflictError, match="exact speaker cluster membership"):
        _save(store, doc)
    assert store.load_document("synthetic").revision == 0


def test_persisted_ranges_must_land_on_original_word_boundaries(tmp_path):
    store, _session, doc, _source = _seed(tmp_path)
    _save(store, doc)
    current = store.load_document("synthetic")
    malformed = deepcopy(split_value(current))
    entry_id = doc.entries[0].entry_id
    malformed["splits"][entry_id]["parts"][0]["end"] = 3
    malformed["splits"][entry_id]["parts"][1]["start"] = 3
    with pytest.raises(DocumentCorruptError, match="word boundary"):
        validate_split_metadata(malformed, current)


def test_canonical_duplicate_speaker_names_rejected_at_write_and_load(tmp_path):
    store, _session, doc, _source = _seed(tmp_path)
    duplicate = _item(doc, at_words=(2,), speakers=("Dave Smith", "Dave  Smith"))
    with pytest.raises(DocumentValidationError, match="distinct names"):
        _save(store, doc, items=duplicate, mutation_id="canonical-duplicate")

    _save(store, doc)
    current = store.load_document(doc.session_id)
    malformed = deepcopy(split_value(current))
    entry_id = doc.entries[0].entry_id
    malformed["splits"][entry_id]["parts"][1]["speaker"] = " Mira   "
    with pytest.raises(DocumentCorruptError, match="distinct speaker names"):
        validate_split_metadata(malformed, current)


def test_unhashable_parent_id_is_a_validation_error(tmp_path):
    store, _session, doc, _source = _seed(tmp_path)
    item = _item(doc)
    item["entry_id"] = []
    with pytest.raises(DocumentValidationError, match="entry_id must be a string"):
        store.save_speaker_splits(
            "synthetic",
            items=[item],
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
            mutation_id="unhashable-parent",
        )


@pytest.mark.parametrize("damage", ["corrupt", "unknown_schema"])
def test_mixed_cluster_admission_fails_closed_on_untrusted_document(tmp_path, damage):
    store, session, doc, _source = _seed(tmp_path)
    _save(store, doc)
    sidecar = session / "recording_document.json"
    if damage == "corrupt":
        sidecar.write_bytes(b"{corrupt")
    else:
        value = json.loads(sidecar.read_text())
        value["version"] = 5
        sidecar.write_text(json.dumps(value))
    assert cluster_is_mixed_excluded(session, "run-1", "1", "sys", "cluster-a")


@pytest.mark.parametrize("delete", [False, True])
def test_modified_or_deleted_parent_rejects_new_split_and_hides_saved_parts(
    tmp_path, delete
):
    store, _session, doc, _source = _seed(tmp_path)
    _save(store, doc)
    current = store.load_document("synthetic")
    edit = {
        "entry_id": current.entries[0].entry_id,
        "expected_digest": current.entries[0].source_digest,
        "text": current.entries[0].text if delete else "changed source text",
        "is_deleted": delete,
    }
    store.apply_edits(
        "synthetic",
        edits=[edit],
        mutation_id="parent-change",
        expected_revision=current.revision,
        expected_source_sha256=current.source_sha256,
    )
    changed = store.load_document("synthetic")
    assert (
        project_recording_document(changed)["effective_transcript"] == []
        if delete
        else [
            row["text"]
            for row in project_recording_document(changed)["effective_transcript"]
        ]
        == ["changed source text"]
    )
    with pytest.raises(DocumentConflictError, match="deleted or text-modified"):
        store.save_speaker_splits(
            "synthetic",
            items=[_item(changed)],
            expected_revision=changed.revision,
            expected_source_sha256=changed.source_sha256,
            mutation_id="stale-split",
        )
    restored = store.undo(
        "synthetic",
        mutation_id="restore-parent",
        expected_revision=changed.revision,
        target_revision=1,
        expected_source_sha256=changed.source_sha256,
    )
    visible = store.snapshot_for_job("synthetic", restored.revision).to_dict()
    assert [row["text"] for row in visible["effective_transcript"]] == [
        "😀 Alpha,",
        " beta!",
    ]


def test_modified_parent_with_original_text_no_longer_projects_saved_parts(tmp_path):
    store, _session, doc, _source = _seed(tmp_path)
    _save(store, doc)
    current = store.load_document("synthetic")
    store.apply_edits(
        "synthetic",
        edits=[
            {
                "entry_id": current.entries[0].entry_id,
                "expected_digest": current.entries[0].source_digest,
                "text": current.entries[0].text,
            }
        ],
        mutation_id="same-text-parent-edit",
        expected_revision=current.revision,
        expected_source_sha256=current.source_sha256,
    )
    changed = store.load_document("synthetic")
    assert changed.entries[0].is_modified
    rows = project_recording_document(changed)["effective_transcript"]
    assert len(rows) == 1
    assert rows[0]["text"] == doc.entries[0].original_text
    assert "parent_entry_id" not in rows[0]


def test_after_stop_two_people_decision_persists_exclusion_before_admission(tmp_path):
    from scarecrow.speaker_review import review_speakers_with_decisions

    store, session, _doc, source = _seed(tmp_path)
    (session / "diarization_sys.json").write_text(
        json.dumps({"segments": [{"start": 0.0, "end": 1.5, "speaker": "cluster-a"}]}),
        encoding="utf-8",
    )
    (session / "embeddings_sys.json").write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "labels": ["cluster-a"],
                "embeddings": [[1.0, 0.0]],
            }
        ),
        encoding="utf-8",
    )
    event = json.loads(source)
    requests = []

    def decision(kind, prompt, *, context, **_kwargs):
        requests.append((kind, prompt, context))
        return SimpleNamespace(
            accepted=True,
            value=json.dumps(
                {
                    "action": "two_people",
                    "expected_revision": context["expected_revision"],
                    "expected_source_sha256": context["expected_source_sha256"],
                    "items": [
                        {
                            "entry_id": context["split_candidates"][0]["entry_id"],
                            "expected_digest": context["split_candidates"][0][
                                "source_digest"
                            ],
                            "at_words": [2],
                            "speakers": ["Mira", "Sam"],
                        }
                    ],
                }
            ),
        )

    library = SimpleNamespace(available=True, model_matches=lambda: False)
    assert review_speakers_with_decisions(
        session,
        1,
        [event],
        request_decision=decision,
        library=library,
    )
    assert requests[0][0] == "speaker"
    assert requests[0][2]["split_candidates"][0]["words"] == [
        "😀",
        "Alpha,",
        "beta!",
    ]
    assert cluster_is_mixed_excluded(session, "run-1", "1", "sys", "cluster-a")
    assert [
        row["text"]
        for row in project_recording_document(store.load_document("synthetic"))[
            "effective_transcript"
        ]
    ] == ["😀 Alpha,", " beta!"]
    assert not (session / "speakers_segments.json").exists()


def test_after_stop_stale_two_people_decision_does_not_publish_split(tmp_path):
    from scarecrow.speaker_review import review_speakers_with_decisions

    store, session, _doc, _source = _seed(tmp_path)
    (session / "diarization_sys.json").write_text(
        json.dumps({"segments": [{"start": 0.0, "end": 1.5, "speaker": "cluster-a"}]})
    )
    (session / "embeddings_sys.json").write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "labels": ["cluster-a"],
                "embeddings": [[1.0, 0.0]],
            }
        )
    )
    event = json.loads((session / "transcript.jsonl").read_text())
    requests = []

    def stale_decision(_kind, _prompt, *, context, **_kwargs):
        requests.append(context)
        if len(requests) == 1:
            current = store.load_document(session.name)
            store.apply_edits(
                session.name,
                edits=[
                    {"entry_id": "late-note", "entry_type": "note", "text": "later"}
                ],
                mutation_id="late-concurrent-edit",
                expected_revision=current.revision,
                expected_source_sha256=current.source_sha256,
            )
        candidate = context["split_candidates"][0]
        return SimpleNamespace(
            accepted=True,
            value=json.dumps(
                {
                    "action": "two_people",
                    "expected_revision": context["expected_revision"],
                    "expected_source_sha256": context["expected_source_sha256"],
                    "items": [
                        {
                            "entry_id": candidate["entry_id"],
                            "expected_digest": candidate["source_digest"],
                            "at_words": [2],
                            "speakers": ["Mira", "Sam"],
                        }
                    ],
                }
            ),
        )

    assert review_speakers_with_decisions(
        session,
        1,
        [event],
        request_decision=stale_decision,
        library=SimpleNamespace(available=True, model_matches=lambda: False),
    )
    current = store.load_document(session.name)
    assert current.revision == 3
    assert HUMAN_SPEAKER_SPLITS_KEY in current.feature_metadata
    assert requests[1]["notice"] == "correction_failed"
    assert requests[1]["expected_revision"] == 2
    assert (
        requests[1]["expected_source_sha256"] == requests[0]["expected_source_sha256"]
    )
    assert [row["entry_id"] for row in requests[1]["split_candidates"]] == [
        row["entry_id"] for row in requests[0]["split_candidates"]
    ]
    assert cluster_is_mixed_excluded(session, "run-1", "1", "sys", "cluster-a")
    assert [
        row["text"]
        for row in project_recording_document(current)["effective_transcript"]
    ] == ["😀 Alpha,", " beta!"]
    assert not current.feature_metadata.get("__recording_voices_v1__")


def test_after_stop_rejects_unhashable_candidate_entry_id(tmp_path):
    from scarecrow.speaker_review import review_speakers_with_decisions

    store, session, _doc, _source = _seed(tmp_path)
    (session / "diarization_sys.json").write_text(
        json.dumps({"segments": [{"start": 0.0, "end": 1.5, "speaker": "cluster-a"}]})
    )
    (session / "embeddings_sys.json").write_text(
        json.dumps(
            {"run_id": "run-1", "labels": ["cluster-a"], "embeddings": [[1.0, 0.0]]}
        )
    )
    event = json.loads((session / "transcript.jsonl").read_text())
    requests = []

    def malformed_decision(_kind, _prompt, *, context, **_kwargs):
        requests.append(context)
        if len(requests) > 1:
            return SimpleNamespace(accepted=False, value="skip")
        return SimpleNamespace(
            accepted=True,
            value=json.dumps(
                {
                    "action": "two_people",
                    "expected_revision": context["expected_revision"],
                    "expected_source_sha256": context["expected_source_sha256"],
                    "items": [
                        {
                            "entry_id": [],
                            "expected_digest": "irrelevant",
                            "at_words": [2],
                            "speakers": ["Mira", "Sam"],
                        }
                    ],
                }
            ),
        )

    assert review_speakers_with_decisions(
        session,
        1,
        [event],
        request_decision=malformed_decision,
        library=SimpleNamespace(available=True, model_matches=lambda: False),
    )
    assert len(requests) == 2
    assert requests[1]["notice"] == "correction_failed"
    current = store.load_document(session.name)
    assert current.revision == 1
    assert current.feature_metadata[HUMAN_SPEAKER_SPLITS_KEY]["value"]["splits"] == {}
    assert cluster_is_mixed_excluded(session, "run-1", "1", "sys", "cluster-a")


def test_after_stop_two_people_decision_requires_two_distinct_names(tmp_path):
    from scarecrow.speaker_review import review_speakers_with_decisions

    store, session, _doc, source = _seed(tmp_path)
    (session / "diarization_sys.json").write_text(
        json.dumps({"segments": [{"start": 0.0, "end": 1.5, "speaker": "cluster-a"}]})
    )
    (session / "embeddings_sys.json").write_text(
        json.dumps(
            {"run_id": "run-1", "labels": ["cluster-a"], "embeddings": [[1.0, 0.0]]}
        )
    )
    event = json.loads(source)
    requests = []

    def one_person_decision(_kind, _prompt, *, context, **_kwargs):
        requests.append(context)
        if len(requests) > 1:
            return SimpleNamespace(accepted=False, value="skip")
        candidate = context["split_candidates"][0]
        return SimpleNamespace(
            accepted=True,
            value=json.dumps(
                {
                    "action": "two_people",
                    "expected_revision": context["expected_revision"],
                    "expected_source_sha256": context["expected_source_sha256"],
                    "items": [
                        {
                            "entry_id": candidate["entry_id"],
                            "expected_digest": candidate["source_digest"],
                            "at_words": [2],
                            "speakers": ["Dave Smith", "Dave  Smith"],
                        }
                    ],
                }
            ),
        )

    assert review_speakers_with_decisions(
        session,
        1,
        [event],
        request_decision=one_person_decision,
        library=SimpleNamespace(available=True, model_matches=lambda: False),
    )
    assert len(requests) == 2
    assert requests[1]["notice"] == "correction_failed"
    assert store.load_document(session.name).revision == 1
    assert cluster_is_mixed_excluded(session, "run-1", "1", "sys", "cluster-a")


def test_mixed_cluster_exclusion_covers_bootstrap_calibration_and_rebuild(
    tmp_path, monkeypatch, capsys
):
    from scarecrow import speaker_review
    from scarecrow.speaker_bootstrap import calibration_collect
    from scarecrow.speaker_bootstrap.cmd_rebuild import _cmd_rebuild
    from scarecrow.speaker_library import SpeakerLibrary

    store, session, doc, _source = _seed(tmp_path)
    _save(store, doc)
    embeddings = {
        "run_id": "run-1",
        "labels": ["cluster-a", "cluster-b"],
        "embeddings": [[1.0, 0.0], [1.0, 0.0]],
    }
    (session / "embeddings_sys.json").write_text(json.dumps(embeddings))
    (session / "diarization_sys.json").write_text(
        json.dumps(
            {
                "segments": [
                    {"start": 0.0, "end": 12.0, "speaker": "cluster-a"},
                    {"start": 13.0, "end": 24.0, "speaker": "cluster-b"},
                ]
            }
        )
    )
    (session / "speakers_segments.json").write_text(
        json.dumps({"segments": {"1": {"cluster-a": "Mira", "cluster-b": "Sam"}}})
    )

    collected, scanned = calibration_collect.collect_labeled_embeddings(tmp_path)
    assert scanned >= 1
    assert [row[3] for row in collected] == ["Sam"]

    library = SimpleNamespace(
        embedding_model="synthetic",
        admit=lambda *_args, **_kwargs: pytest.fail("excluded bootstrap admission"),
    )
    monkeypatch.setattr(
        speaker_review,
        "_get_centroid_embedding",
        lambda *_args, **_kwargs: pytest.fail("excluded bootstrap embedding read"),
    )
    speaker_review._admit_pair(
        session, 1, "cluster-a", "Mira", "sys", 5.0, library, None
    )

    admitted = []
    monkeypatch.setattr(
        SpeakerLibrary,
        "admit",
        lambda self, name, embedding, meta: (
            admitted.append((name, embedding, meta))
            or SimpleNamespace(ok=True, sample_id="synthetic-sample")
        ),
    )
    assert _cmd_rebuild(["--recordings-dir", str(tmp_path), "--dry-run"]) == 0
    assert [row[0] for row in admitted] == ["Sam"]
    assert (
        "1 sample (1 candidate, 0 rejected by admit gates)" in capsys.readouterr().out
    )
