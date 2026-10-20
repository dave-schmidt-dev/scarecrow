"""Removed lines and roster names survive corrections and the finished recording.

Synthetic members A (mic), B and C (sys); the removed line carries a marker word
that must never reach a revised summary, a report or a model call.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scarecrow import recording_voice_assignments as rva
from scarecrow.live_speaker_labels import JOURNAL_FILENAME
from scarecrow.recording_document import (
    MAX_HISTORY_BYTES,
    DocumentCorruptError,
    DocumentSourceConflictError,
)
from scarecrow.recording_document_history import history_bytes
from scarecrow.recording_document_projection import (
    ROSTER_NAMES_KEY,
    project_recording_document,
    validate_projection_metadata,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_summary_selection import metadata_correction, publish_metadata
from scarecrow.summarizer.events import _read_events
from scarecrow.summarizer.generation import (
    admit_generation,
    generate_summary_version,
)
from scarecrow.summarizer.stored_snapshot import admission_events, admission_prompts
from scarecrow.summarizer.targeted_edits import (
    admit_targeted_edit,
    apply_targeted_edits,
    publish_human_revision,
)
from tests.test_summary_requests import ExistingOwner, FakeCompletion, fake_pdf
from tests.test_summary_roster import (
    GONE,
    A,
    B,
    C,
    _journal,
    _op,
    _seed,
    assign,
    detect,
    exclude,
    roster,
    undo,
)

OPS = [
    roster(),
    detect("line_0", A, "c:mic:1"),
    detect("line_1", B, "c:sys:1"),
    detect("line_2", B, "c:sys:1"),
    exclude("line_1"),
]


def _names(store, recording="synthetic") -> dict[str, str]:
    projection = project_recording_document(store.load_document(recording))
    return {v["entry_id"]: v.get("speaker") for v in projection["effective_transcript"]}


def _version_files(session: Path, version: str) -> dict[str, bytes]:
    root = session / "summary_versions" / version
    return {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}


def _without_snapshot(node):
    """Drop the document snapshot (the document's own record keeps every entry)."""
    if isinstance(node, dict):
        return {k: _without_snapshot(v) for k, v in node.items() if k != "snapshot"}
    if isinstance(node, list):
        return [_without_snapshot(v) for v in node]
    return node


def assert_removed_line_absent(files: dict[str, bytes]) -> None:
    """The removed text is in no rendered report, prompt, event or request record."""
    for name, data in files.items():
        if name.endswith(".json"):
            data = json.dumps(_without_snapshot(json.loads(data))).encode()
        assert GONE.encode() not in data, name


def _revision(store) -> int:
    return store.load_document("synthetic").revision


# ------------------------------------------------- correction rounds (item b)


def test_human_revision_keeps_roster_names_and_stays_without_the_removed_line(
    tmp_path,
):
    store, session, _ = _seed(tmp_path, OPS)  # nothing published to the document yet
    outcome = publish_human_revision(
        store,
        "synthetic",
        session / "summary.md",
        "human text",
        expected_revision=0,
        admission_id="human",
        pdf_adapter=fake_pdf,
    )
    assert outcome.code == "ok"
    files = _version_files(session, "human")
    assert_removed_line_absent(files)
    events = admission_events(json.loads(files["input.json"]))
    assert GONE not in json.dumps(events)
    assert events[0]["text"] == "Attendees: A, B, C"
    lines = {e["text"]: e["speaker"] for e in events if "speaker" in e}
    assert lines["Closing remarks."] == "B"  # not the diarization name
    # Human versions defer HTML/PDF; the on-demand child renders the same names.
    assert "summary.html" not in files
    from scarecrow.summarizer.derivatives import ensure_version_derivatives

    child = ensure_version_derivatives(
        store, "synthetic", "human", pdf_adapter=fake_pdf
    ).version
    rendered = _version_files(session, child.version_id)
    assert_removed_line_absent(rendered)
    assert b"Attendees: A, B, C" in rendered["summary.html"]


def test_human_revision_after_undo_restores_the_line(tmp_path):
    store, session, _ = _seed(tmp_path, [*OPS, undo("x1")])
    publish_human_revision(
        store,
        "synthetic",
        session / "summary.md",
        "human text",
        expected_revision=0,
        admission_id="human",
        pdf_adapter=fake_pdf,
    )
    events = admission_events(
        json.loads(_version_files(session, "human")["input.json"])
    )
    assert GONE in json.dumps(events)


def test_targeted_edit_round_sends_no_removed_line_and_publishes_none(tmp_path):
    store, session, job = _seed(tmp_path, OPS)
    admission = admit_targeted_edit(
        store,
        "synthetic",
        0,
        job,
        ["fix the order"],
        parent_path=session / "summary.md",
        admission_id="round",
        context_budget=4096,
    )
    owner = ExistingOwner(FakeCompletion(outputs=["## Summary\nrevised"]))
    assert apply_targeted_edits(
        session,
        ["fix the order"],
        store=store,
        admission=admission,
        owner=owner,
        pdf_adapter=fake_pdf,
    )
    assert GONE not in json.dumps(owner.llm.calls)
    files = _version_files(session, "round")
    assert_removed_line_absent(files)
    events = admission_events(json.loads(files["input.json"]))
    assert GONE not in json.dumps(events)
    assert events[0]["text"] == "Attendees: A, B, C"


# -------------------------------- one boundary after Process (items a, c, 3)

PICKED = [*OPS[:4], assign("line_2", C), exclude("line_1")]


def _publish(store, session):
    return rva.publish_live_speakers(store, "synthetic", session_dir=session)


def test_publication_hides_removed_lines_and_names_every_kept_line(tmp_path):
    store, session, _ = _seed(tmp_path, PICKED)
    receipt = _publish(store, session)
    assert receipt is not None
    doc = store.load_document("synthetic")
    assert doc.revision == 1  # one mutation carries names and removals
    projection = project_recording_document(doc)
    shown = {v["entry_id"]: v["speaker"] for v in projection["effective_transcript"]}
    assert shown == {"line_0": "A", "line_2": "C"}  # line_1 is gone
    assert projection["visibility"]["line_1"] is False
    # Provenance: only the picked line is a human override; the rest is automatic.
    assert {
        entry_id
        for entry_id, decision in doc.entry_voice_overrides.items()
        if decision["provenance"] == "human"
    } == {"line_2"}
    assert doc.entry_voice_overrides["line_0"]["provenance"] == "live_detect"
    assert doc.entry_voice_overrides["line_0"]["remember"] is False
    assert doc.entry_voice_overrides["line_2"]["provenance"] == "human"
    assert doc.roster_names["entries"] == {"line_0": 0}
    assert [doc.roster_names["members"][i] for i in (0,)] == ["A"]
    assert GONE not in doc.get_corrected_transcript_text()  # no journal argument


def test_automatic_roster_name_beats_diarization_and_loses_to_a_human_decision(
    tmp_path,
):
    store, session, _ = _seed(tmp_path, [*OPS[:4], exclude("line_1")])
    _publish(store, session)
    assert _names(store) == {"line_0": "A", "line_2": "B"}  # not "Diarized Dana"
    doc = store.load_document("synthetic")
    receipt = store.recording_voice_assign(
        "synthetic",
        run_id="run-A",
        segment_id="1",
        source="sys",
        cluster_label="SPEAKER_00",
        name="Owner Fix",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="owner-fix",
        entry_id="line_2",
        confirm_whole_entry=True,
    )
    assert receipt is not None
    assert _names(store)["line_2"] == "Owner Fix"
    assert _names(store)["line_0"] == "A"


def test_consumers_need_no_journal_after_publication(tmp_path):
    store, session, job = _seed(tmp_path, PICKED)
    _publish(store, session)
    (session / JOURNAL_FILENAME).unlink()
    events = _read_events(session / "transcript.jsonl")  # reports, review, reprocess
    assert GONE not in json.dumps(events)
    lines = {e["text"]: e["speaker"] for e in events if e.get("speaker")}
    assert lines == {"Opening remarks.": "A", "Closing remarks.": "C"}
    admission = admit_generation(
        store,
        "synthetic",
        _revision(store),
        job,
        admission_id="after",
        context_budget=8192,
    )
    assert GONE not in json.dumps(admission_events(admission.to_dict()))
    assert GONE not in "".join(
        p["user"] for p in admission_prompts(admission.to_dict())
    )


def test_republishing_is_idempotent_and_does_not_redelete_a_restored_line(tmp_path):
    store, session, _ = _seed(tmp_path, PICKED)
    first = _publish(store, session)
    assert _publish(store, session).mutation_id == first.mutation_id
    assert _revision(store) == 1
    doc = store.load_document("synthetic")
    entry = next(e for e in doc.entries if e.entry_id == "line_1")
    store.apply_edits(
        "synthetic",
        edits=[
            {
                "entry_id": "line_1",
                "text": entry.text,
                "is_deleted": False,
                "expected_digest": entry.source_digest,
            }
        ],
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="restore-line",
    )
    assert "line_1" in _names(store)  # the owner brought it back through history
    assert _publish(store, session).mutation_id == first.mutation_id
    assert "line_1" in _names(store)  # not removed again


def test_undo_before_stop_leaves_the_line_visible(tmp_path):
    store, session, _ = _seed(tmp_path, [*OPS, undo("x1")])
    _publish(store, session)
    shown = _names(store)
    assert shown == {"line_0": "A", "line_1": "B", "line_2": "B"}
    assert GONE in store.load_document("synthetic").get_corrected_transcript_text()


def test_open_set_removal_is_published_without_inventing_roster_names(tmp_path):
    store, session, _ = _seed(tmp_path, [exclude("line_1")])
    assert _publish(store, session) is not None
    doc = store.load_document("synthetic")
    assert doc.roster_names == {} and doc.entry_voice_overrides == {}
    assert "line_1" not in _names(store)


def test_removed_line_with_an_owner_edit_keeps_the_edit(tmp_path):
    store, session, _ = _seed(tmp_path, OPS)
    doc = store.load_document("synthetic")
    entry = next(e for e in doc.entries if e.entry_id == "line_1")
    store.apply_edits(
        "synthetic",
        edits=[
            {
                "entry_id": "line_1",
                "text": "edited stray",
                "is_deleted": False,
                "expected_digest": entry.source_digest,
            }
        ],
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="edit-line",
    )
    _publish(store, session)
    after = store.load_document("synthetic")
    line = next(e for e in after.entries if e.entry_id == "line_1")
    assert line.is_deleted and line.text == "edited stray"


def test_compact_publication_reloads_and_undo_restores_long_call(tmp_path):
    count = 1500
    session = tmp_path / "long"
    session.mkdir()
    (session / "transcript.jsonl").write_text(
        "".join(
            json.dumps({"type": "transcript", "text": f"line {i}", "source": "mic"})
            + "\n"
            for i in range(count)
        )
    )
    original = (session / "transcript.jsonl").read_bytes()
    ops = [roster(), *[detect(f"line_{i}", A) for i in range(count)], exclude("line_7")]
    (session / JOURNAL_FILENAME).write_text("".join(json.dumps(o) + "\n" for o in ops))
    store = RecordingDocumentStore(tmp_path)
    assert rva.publish_live_speakers(store, "long", session_dir=session) is not None
    restarted = RecordingDocumentStore(tmp_path)
    doc = restarted.load_document("long")
    assert len(doc.entry_voice_overrides) > 1000
    assert history_bytes(doc.history[-1:]) < MAX_HISTORY_BYTES
    shown = _names(restarted, "long")
    assert len(shown) == count - 1 and set(shown.values()) == {"A"}
    assert "line_7" not in shown
    restarted.undo(
        "long",
        mutation_id="undo-publication",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
    )
    restored = restarted.load_document("long")
    assert restored.entry_voice_overrides == {} and restored.roster_names == {}
    assert len(_names(restarted, "long")) == count
    assert all(name is None for name in _names(restarted, "long").values())
    assert (session / "transcript.jsonl").read_bytes() == original


# ------------------------------------------------------------ record format


@pytest.mark.parametrize(
    "value",
    [
        {"members": ["A"], "entries": {"line_0": 1}},  # index out of range
        {"members": [""], "entries": {}},  # blank member
        {"members": ["A"], "entries": {"line_0": True}},  # not an int
        {"members": "A", "entries": {}},
    ],
)
def test_malformed_roster_record_is_rejected(value):
    base = {"recording_id": "synthetic", "source_sha256": "0" * 64}
    with pytest.raises(DocumentCorruptError):
        validate_projection_metadata(
            ROSTER_NAMES_KEY, metadata_correction({**base, **value})
        )


def test_a_roster_record_from_another_source_is_refused(tmp_path):
    store, session, _ = _seed(tmp_path, OPS)
    doc = store.load_document("synthetic")
    foreign = metadata_correction(
        {
            "recording_id": "synthetic",
            "source_sha256": "f" * 64,
            "members": ["A"],
            "entries": {"line_0": 0},
        }
    )
    publish_metadata(
        store, session, doc, {ROSTER_NAMES_KEY: foreign}, "foreign", "digest", "test"
    )
    with pytest.raises(DocumentSourceConflictError):
        store.load_document("synthetic")


# --------------------------------- the Process summary stays current (item 3)


def _select_summary(store, job, admission_id="process") -> str:
    """What Process does before publication: build and select a journal summary."""
    admission = admit_generation(
        store,
        "synthetic",
        _revision(store),
        job,
        admission_id=admission_id,
        context_budget=8192,
    )
    outcome = generate_summary_version(
        store,
        admission,
        owner=ExistingOwner(FakeCompletion()),
        select=True,
        pdf_adapter=fake_pdf,
    )
    assert outcome.selection == "selected"
    return admission_id


def _projection(store) -> dict:
    return project_recording_document(store.load_document("synthetic"))


def _owner_edit(store, kind: str) -> None:
    doc = store.load_document("synthetic")
    entry = next(e for e in doc.entries if e.entry_id == "line_0")
    guard = {
        "expected_revision": doc.revision,
        "expected_source_sha256": doc.source_sha256,
    }
    if kind == "voice":
        store.recording_voice_assign(
            "synthetic",
            run_id="run-A",
            segment_id="1",
            source="sys",
            cluster_label="SPEAKER_00",
            name="Owner Fix",
            mutation_id="owner-rename",
            entry_id="line_2",
            confirm_whole_entry=True,
            **guard,
        )
        return
    edit = {
        "text": "owner edit" if kind == "text" else entry.text,
        "is_deleted": kind == "delete",
        "entry_id": "line_0",
        "expected_digest": entry.source_digest,
    }
    store.apply_edits("synthetic", edits=[edit], mutation_id=f"owner-{kind}", **guard)


def test_roster_summary_selected_before_publication_stays_current(tmp_path):
    store, session, job = _seed(tmp_path, PICKED)
    version = _select_summary(store, job)
    before = _projection(store)
    assert before["selected_summary_stale"] is False
    assert _publish(store, session) is not None
    after = _projection(store)  # names and the removal changed the input digest
    assert after["input_digest"] != before["input_digest"]
    assert after["selected_summary_version_id"] == version
    assert after["selected_summary_stale"] is False
    assert store.load_document("synthetic").summary_text is not None  # still resolves
    assert _publish(store, session).mutation_id  # idempotent, still current
    assert _projection(store)["selected_summary_stale"] is False


@pytest.mark.parametrize("kind", ["text", "delete", "voice"])
def test_an_owner_edit_after_publication_marks_the_summary_out_of_date(tmp_path, kind):
    store, session, job = _seed(tmp_path, PICKED)
    _select_summary(store, job)
    _publish(store, session)
    assert _projection(store)["selected_summary_stale"] is False
    _owner_edit(store, kind)
    assert _projection(store)["selected_summary_stale"] is True


def test_restoring_the_removed_line_marks_the_summary_out_of_date(tmp_path):
    store, session, job = _seed(tmp_path, PICKED)
    _select_summary(store, job)
    _publish(store, session)
    doc = store.load_document("synthetic")
    entry = next(e for e in doc.entries if e.entry_id == "line_1")
    store.apply_edits(
        "synthetic",
        edits=[
            {
                "entry_id": "line_1",
                "text": entry.text,
                "is_deleted": False,
                "expected_digest": entry.source_digest,
            }
        ],
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="restore",
    )
    assert _projection(store)["selected_summary_stale"] is True


def test_open_set_human_names_and_removals_keep_the_summary_current(tmp_path):
    ops = [
        _op("l1", op="label", speaker_id="ls:60", name="Human Hana"),
        _op("a1", op="assign", entry_id="line_2", speaker_id="ls:60", scope="turn"),
        exclude("line_1"),
    ]
    store, session, job = _seed(tmp_path, ops)
    _select_summary(store, job)
    before = _projection(store)["input_digest"]
    assert _publish(store, session) is not None
    after = _projection(store)
    assert after["input_digest"] != before  # the same false flag existed for names
    assert after["selected_summary_stale"] is False
    assert _names(store)["line_2"] == "Human Hana"


def test_a_summary_built_from_other_content_is_left_out_of_date(tmp_path):
    store, session, job = _seed(tmp_path, [])  # the journal was empty at Process time
    _select_summary(store, job)
    _journal(session, PICKED)  # ...and only later gained names and a removal
    _publish(store, session)
    assert _projection(store)["selected_summary_stale"] is True


def test_a_summary_already_out_of_date_stays_out_of_date(tmp_path):
    store, session, job = _seed(tmp_path, PICKED)
    _select_summary(store, job)
    _owner_edit(store, "text")  # changed before the publication
    assert _projection(store)["selected_summary_stale"] is True
    _publish(store, session)
    assert _projection(store)["selected_summary_stale"] is True
