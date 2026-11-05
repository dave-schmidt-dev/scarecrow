"""Strict post-stop journal resolution and saved split preservation."""

from __future__ import annotations

import json
import os

import pytest

from scarecrow import recording_voice_assignments as publisher
from scarecrow.live_speaker_journal_reads import JournalUnavailable, read_journal_strict
from scarecrow.live_speaker_labels import JOURNAL_FILENAME, validate_op
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_effective_snapshot import effective_snapshot_for_document
from scarecrow.recording_live_publication import _summary_saw
from scarecrow.summarizer.generation import admit_generation
from tests._speaker_handoff_support import _selected_live_split_recording
from tests.test_summary_release_currency import _ReleaseOwner
from tests.test_summary_requests import (
    synthetic,
)


def _detect(op_id: str, line: int, speaker: str, name: str) -> dict:
    return {
        "op": "detect",
        "op_id": op_id,
        "ts": 1.0,
        "entry_id": f"line_{line}",
        "speaker_id": speaker,
        "name": name,
        "confidence": 0.9,
    }


def test_strict_reader_accepts_valid_final_row_without_newline(tmp_path):
    path = tmp_path / JOURNAL_FILENAME
    raw = json.dumps(_detect("no-final-newline", 0, "ls:1", "Library Lee")).encode()
    path.write_bytes(raw)

    ops, actual, present = read_journal_strict(path, validate_op)

    assert present and actual == raw
    assert ops[0]["name"] == "Library Lee"


@pytest.mark.parametrize("kind", ["symlink", "directory", "fifo", "oversized", "row"])
def test_strict_reader_rejects_unavailable_journal_shapes(tmp_path, kind):
    path = tmp_path / JOURNAL_FILENAME
    if kind == "symlink":
        target = tmp_path / "target.jsonl"
        target.write_text(json.dumps(_detect("target", 0, "ls:1", "Lee")))
        path.symlink_to(target)
    elif kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "oversized":
        path.write_bytes(b" " * (2 * 1024 * 1024 + 1))
    else:
        path.write_bytes(b"x" * (16 * 1024 + 1))

    with pytest.raises(JournalUnavailable):
        read_journal_strict(path, validate_op)


def test_strict_reader_rejects_journal_changed_during_read(tmp_path, monkeypatch):
    path = tmp_path / JOURNAL_FILENAME
    path.write_text(json.dumps(_detect("changing", 0, "ls:1", "Lee")) + "\n")
    original_read = os.read
    changed = False

    def mutate_after_first_read(descriptor, size):
        nonlocal changed
        chunk = original_read(descriptor, size)
        if chunk and not changed:
            changed = True
            with path.open("ab") as stream:
                stream.write(b"\n")
        return chunk

    monkeypatch.setattr(os, "read", mutate_after_first_read)
    with pytest.raises(JournalUnavailable, match="changed_during_read"):
        read_journal_strict(path, validate_op)


def test_corrupt_journal_rejects_admission_without_changing_artifacts(tmp_path):
    store, session, job = synthetic(tmp_path)
    transcript = [
        {"type": "transcript", "text": "synthetic one", "source": "sys"},
        {"type": "transcript", "text": "synthetic two", "source": "mic"},
    ]
    raw = "".join(json.dumps(event) + "\n" for event in transcript).encode()
    (session / "transcript.jsonl").write_bytes(raw)
    journal = session / JOURNAL_FILENAME
    journal.write_text("{not json\n[1]\n")
    before = {
        path.name: path.read_bytes()
        for path in [session / "transcript.jsonl", journal, *session.glob("*.wav")]
    }

    with pytest.raises(ValueError, match="speaker_journal_unavailable"):
        admit_generation(
            store,
            session.name,
            0,
            job,
            admission_id="broken-journal",
            context_budget=8192,
        )

    assert {
        path.name: path.read_bytes()
        for path in [session / "transcript.jsonl", journal, *session.glob("*.wav")]
    } == before


@pytest.mark.parametrize("with_unrelated_journal", [False, True])
def test_configured_default_preserves_saved_manual_split(
    tmp_path, with_unrelated_journal
):
    store, session, _job = synthetic(tmp_path)
    transcript = [
        {"type": "session_start", "mic_speaker_default_identity": "Configured Mic"},
        {
            "type": "transcript",
            "text": "I will  draft the agenda.",
            "source": "mic",
            "elapsed": 1.0,
            "run_id": "run-1",
            "segment_id": "1",
            "cluster_label": "mic-cluster",
            "membership_proven": True,
            "words": [
                [0.0, 0.2, "I"],
                [0.2, 0.4, "will"],
                [0.4, 0.7, "draft"],
                [0.7, 0.9, "the"],
                [0.9, 1.2, "agenda."],
            ],
        },
        {
            "type": "transcript",
            "text": "A system turn stays intact.",
            "source": "sys",
            "elapsed": 2.0,
        },
    ]
    raw = "".join(json.dumps(event) + "\n" for event in transcript).encode()
    (session / "transcript.jsonl").write_bytes(raw)
    doc = store.load_document(session.name)
    entry = doc.entries[0]
    store.save_speaker_splits(
        session.name,
        items=[
            {
                "entry_id": entry.entry_id,
                "expected_digest": entry.source_digest,
                "at_words": [2],
                "speakers": ["Human One", "Human Two"],
            }
        ],
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="saved-split-with-mic-default",
    )
    if with_unrelated_journal:
        (session / JOURNAL_FILENAME).write_text(
            json.dumps(_detect("unrelated-detect", 1, "ls:73", "Library Lee")) + "\n"
        )

    snapshot = effective_snapshot_for_document(
        store.load_document(session.name), session
    ).to_dict()
    children = [
        row
        for row in snapshot["effective_transcript"]
        if row.get("parent_entry_id") == entry.entry_id
    ]
    assert [row["entry_id"] for row in children] == [
        f"{entry.entry_id}~human-1",
        f"{entry.entry_id}~human-2",
    ]
    assert [row["speaker"] for row in children] == ["Human One", "Human Two"]
    assert [row["text"] for row in children] == ["I will", "  draft the agenda."]
    assert [(row["source_start"], row["source_end"]) for row in children] == [
        (0, 6),
        (6, len(transcript[1]["text"])),
    ]
    assert (session / "transcript.jsonl").read_bytes() == raw


def test_prompt_only_roster_drift_marks_summary_stale_when_rows_do_not_change(
    tmp_path,
):
    from types import SimpleNamespace

    from scarecrow.live_speaker_labels import JOURNAL_FILENAME
    from scarecrow.live_speaker_roster import roster_op_from_names
    from scarecrow.native_runtime.summary_versions import prepare_pipeline_admission
    from scarecrow.recording_summary_selection import processing_summary_lease
    from scarecrow.summarizer.generation import generate_summary_version
    from tests.test_summary_requests import (
        ExistingOwner,
        FakeCompletion,
        fake_pdf,
        synthetic,
    )

    store, session, job = synthetic(tmp_path)
    source = json.dumps({"type": "note", "tag": "TASK", "text": "Agenda"}) + "\n"
    (session / "transcript.jsonl").write_text(source)
    admission = prepare_pipeline_admission(
        store, SimpleNamespace(session_dir=session), job, context_budget=4096
    )
    owner = ExistingOwner(FakeCompletion())
    with processing_summary_lease(SimpleNamespace(session_dir=session)):
        result = generate_summary_version(
            store,
            admission,
            owner=owner,
            select=True,
            pdf_adapter=fake_pdf,
        )
    assert result.selection == "selected"
    before = effective_snapshot_for_document(
        store.load_document(session.name), session
    ).to_dict()
    assert before["effective_transcript"] == []
    roster = roster_op_from_names([("Silent Lee", "sys")], [])
    (session / JOURNAL_FILENAME).write_text(json.dumps(roster) + "\n")

    after = effective_snapshot_for_document(
        store.load_document(session.name), session
    ).to_dict()

    assert after["effective_transcript"] == before["effective_transcript"]
    assert after["selected_summary_stale"] is True


def test_journal_change_after_checkpoint_invalidates_release_proof(
    tmp_path, monkeypatch
):
    store, session, marker, _owner, _admission, _source, _journal, _parent = (
        _selected_live_split_recording(tmp_path)
    )
    source = (session / "transcript.jsonl").read_bytes()
    journal = session / JOURNAL_FILENAME
    before = journal.read_bytes()
    observed = []
    publish = publisher.publish_live_speakers_after_release

    def change_journal_after_proof():
        with journal.open("ab") as stream:
            stream.write(
                json.dumps(
                    {
                        "op": "label",
                        "op_id": "late-live-label",
                        "ts": 10.0,
                        "speaker_id": "ls:60",
                        "name": "Late Name",
                    }
                ).encode()
                + b"\n"
            )

    marker.before_release = change_journal_after_proof

    def observe(
        path,
        document_store=None,
        *,
        selection_proof=None,
        require_release_proof=False,
    ):
        observed.append(selection_proof)
        return publish(
            path,
            document_store,
            selection_proof=selection_proof,
            require_release_proof=require_release_proof,
        )

    monkeypatch.setattr(publisher, "publish_live_speakers_after_release", observe)
    _ReleaseOwner(marker, store).complete_postprocessing()

    assert observed[0] is not None
    assert journal.read_bytes() != before
    assert (session / "transcript.jsonl").read_bytes() == source
    assert effective_snapshot_for_document(
        store.load_document(session.name), session
    ).to_dict()["selected_summary_stale"]


def test_configured_default_and_source_change_invalidate_release_proof(
    tmp_path, caplog
):
    from scarecrow.recording_live_publication import SelectedSummaryReleaseProof

    store, session, marker, worker, _admission, source, _journal, _parent = (
        _selected_live_split_recording(tmp_path, "configured-default")
    )
    revision_before_drift = store.load_document(session.name).revision
    audio = (session / "audio.wav").read_bytes()
    events = [json.loads(line) for line in source.splitlines()]

    def change_default_after_proof():
        events[0]["mic_speaker_default_identity"] = "Changed Mic"
        (session / "transcript.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in events)
        )

    marker.before_release = change_default_after_proof
    _ReleaseOwner(marker, store).complete_postprocessing()

    checkpoint = json.loads((session / ".native-pipeline.json").read_text())
    proof = SelectedSummaryReleaseProof.from_payload(
        checkpoint.get("selected_summary_release_proof")
    )
    assert proof is not None
    assert proof.configured_default_identity == "Configured Mic"
    conflicted = store.load_document(session.name)
    assert conflicted.has_conflict
    assert conflicted.revision == revision_before_drift
    assert worker.llm.calls
    assert (session / "audio.wav").read_bytes() == audio
    assert "selected summary comparison unavailable" not in caplog.text
    assert "live speaker publication failed" not in caplog.text


def test_tampered_release_receipt_cannot_rebase_summary_on_retry(tmp_path, monkeypatch):
    store, session, marker, owner, _admission, _source, _journal, _parent = (
        _selected_live_split_recording(tmp_path)
    )
    selected_before = store.load_document(session.name).summary_selection.copy()
    original_publish = publisher.publish_live_speakers
    fail = True

    def fail_before_document_commit(*args, **kwargs):
        nonlocal fail
        if fail:
            fail = False
            raise OSError("synthetic publication interruption")
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(publisher, "publish_live_speakers", fail_before_document_commit)
    _ReleaseOwner(marker, store).complete_postprocessing()
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint["selected_summary_release_proof"]["proof_digest"] = "0" * 64
    checkpoint_path.write_text(json.dumps(checkpoint))
    calls_before_retry = len(owner.llm.calls)

    _ReleaseOwner(marker, store).complete_postprocessing()

    current = store.load_document(session.name)
    effective = effective_snapshot_for_document(current, session).to_dict()
    assert effective["selected_summary_stale"]
    assert current.summary_selection["version_id"] == selected_before["version_id"]
    assert current.summary_selection.get("current_input_digest") == selected_before.get(
        "current_input_digest"
    )
    assert len(owner.llm.calls) == calls_before_retry


@pytest.mark.parametrize(
    "identity_case",
    [
        "library-named",
        "human-confirmed",
        "unnamed",
        "configured-default",
        "provisional",
    ],
)
def test_release_keeps_timed_live_split_summary_current(
    tmp_path, monkeypatch, identity_case
):
    store, session, marker, _worker, _admission, source, journal, parent_id = (
        _selected_live_split_recording(tmp_path, identity_case)
    )
    publish = publisher.publish_live_speakers_after_release
    observations = {}

    def observe_release(
        path,
        document_store=None,
        *,
        selection_proof=None,
        require_release_proof=False,
    ):
        observations["proof"] = selection_proof
        released = store.load_document(session.name)
        observations["events_match"] = _summary_saw(
            released.summary_selection,
            session,
            effective_snapshot_for_document(released, session).to_dict(),
        )
        return publish(
            path,
            document_store,
            selection_proof=selection_proof,
            require_release_proof=require_release_proof,
        )

    monkeypatch.setattr(
        publisher, "publish_live_speakers_after_release", observe_release
    )
    _ReleaseOwner(marker, store).complete_postprocessing()

    current = RecordingDocumentStore(tmp_path).load_document(session.name)
    effective = effective_snapshot_for_document(current, session).to_dict()
    children = [
        row
        for row in effective["effective_transcript"]
        if row.get("parent_entry_id") == parent_id
    ]
    assert observations["proof"] is not None
    assert observations["events_match"]
    assert len(children) == 2
    expected_name = {
        "library-named": "Library Lee",
        "human-confirmed": "Confirmed Lee",
        "unnamed": None,
        "configured-default": "Configured Mic",
        "provisional": None,
    }[identity_case]
    assert [row.get("speaker") for row in children] == [expected_name, expected_name]
    assert all("source_start" not in row for row in children)
    assert effective["effective_transcript"][-1]["speaker"] == "Library Other"
    assert not effective["selected_summary_stale"]
    assert (session / "transcript.jsonl").read_bytes() == source
    assert (session / JOURNAL_FILENAME).read_bytes() == journal
