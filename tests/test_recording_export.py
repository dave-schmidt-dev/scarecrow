"""Public golden exports and canonical human/split/participant resolution."""

import itertools
import json
from dataclasses import asdict

import pytest

from scarecrow.recording_document import DocumentValidationError
from scarecrow.recording_document_snapshot import RecordingJobSnapshot
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_export import ExportOptions, render_export

PRIVATE = "PRIVATE_SENTINEL"


def options(format="md", **switches):
    return ExportOptions(
        format=format,
        **{
            key: switches.get(key, True)
            for key in (
                "speakers",
                "timestamps",
                "summary",
                "notes",
                "tasks",
                "participants",
            )
        },
    )


def frozen(value):
    return RecordingJobSnapshot(json.dumps(value, sort_keys=True).encode())


def fixture_snapshot():
    return frozen(
        {
            "recording_id": "synthetic",
            "source_digest": "a" * 64,
            "input_digest": "b" * 64,
            "projection_digest": "c" * 64,
            "effective_transcript": [
                {
                    "entry_id": "line_0",
                    "text": "Visible words",
                    "speaker": "Avery",
                    "elapsed": 1.25,
                },
                {"text": PRIVATE, "is_deleted": True},
                {"text": PRIVATE, "split_hidden": True},
            ],
            "annotations": [
                {"text": "Public note", "tag": "NOTE", "elapsed": 2.0},
                {"text": PRIVATE, "tag": "CONTEXT"},
                {"text": PRIVATE, "tag": "NOTE", "is_deleted": True},
            ],
            "summary_text": "Human summary.\n\n## Action Items\n- [ ] Reviewed task\n",
            "tasks": ["Reviewed task"],
            "selected_summary_stale": False,
            "participant_metadata": {
                "participants": [
                    {
                        "name": "Avery",
                        "organization": "Example",
                        "organizationRole": "internal",
                        "member_id": PRIVATE,
                    }
                ]
            },
            "entries": [{"original_text": PRIVATE}],
            "human_draft": {"intent_id": PRIVATE, "payload": {"text": PRIVATE}},
            "text_edit_mapping": {"original_text": PRIVATE},
            "history": [PRIVATE],
        }
    )


@pytest.mark.parametrize("format", ["md", "txt", "json"])
def test_golden_public_output_is_deterministic_and_allowlisted(format):
    snapshot = fixture_snapshot()
    result = render_export(snapshot, options(format))
    assert result == render_export(snapshot, options(format))
    text = result.content.decode()
    assert PRIVATE not in text
    assert all(
        key not in text
        for key in (
            "original_text",
            "human_draft",
            "intent_id",
            "history",
            "source_digest",
            "input_digest",
            "member_id",
        )
    )
    if format == "md":
        assert text == (
            "## Participants\n\n- Avery \\(Example · internal\\)\n\n"
            "## Summary\n\nHuman summary.\n\n"
            "## Tasks\n\n- [ ] Reviewed task\n\n"
            "## Notes\n\n- [00:00:02.000] NOTE: Public note\n\n"
            "## Transcript\n\n[00:00:01.250] Avery: Visible words\n"
        )
    elif format == "txt":
        assert text == (
            "Participants\n\nAvery (Example · internal)\n\n"
            "Summary\n\nHuman summary.\n\nTasks\n\n- Reviewed task\n\n"
            "Notes\n\n[00:00:02.000] NOTE: Public note\n\n"
            "Transcript\n\n[00:00:01.250] Avery: Visible words\n"
        )
    else:
        assert json.loads(text) == {
            "schema_version": 1,
            "warnings": [],
            "transcript": [
                {"text": "Visible words", "speaker": "Avery", "elapsed": 1.25}
            ],
            "summary": "Human summary.",
            "tasks": ["Reviewed task"],
            "notes": [{"text": "Public note", "tag": "NOTE", "elapsed": 2.0}],
            "participants": [
                {
                    "name": "Avery",
                    "organization": "Example",
                    "organizationRole": "internal",
                }
            ],
        }


@pytest.mark.parametrize("switches", list(itertools.product([False, True], repeat=6)))
def test_each_option_independently_controls_public_fields(switches):
    names = ("speakers", "timestamps", "summary", "notes", "tasks", "participants")
    chosen = options("json", **dict(zip(names, switches, strict=True)))
    result = json.loads(render_export(fixture_snapshot(), chosen).content)
    assert ("speaker" in result["transcript"][0]) == chosen.speakers
    assert ("elapsed" in result["transcript"][0]) == chosen.timestamps
    for key in names[2:]:
        assert (key in result) == getattr(chosen, key)
    assert PRIVATE not in json.dumps(result)


def test_stale_summary_warning_and_options_digest_cover_every_switch():
    value = fixture_snapshot().to_dict()
    value["selected_summary_stale"] = True
    identities = set()
    for format in ("md", "txt", "json"):
        result = render_export(frozen(value), options(format))
        assert result.warnings == ("selected_summary_stale",)
        assert (
            "selected_summary_stale" in result.content.decode()
            if format == "json"
            else "out of date" in result.content.decode()
        )
        identities.add(result.options_digest)
    base = options()
    for key in ("speakers", "timestamps", "summary", "notes", "tasks", "participants"):
        identities.add(options(**{key: False}).digest)
    assert len(identities) == 9
    assert (
        render_export(frozen(value), options(summary=False, tasks=False)).warnings == ()
    )
    with pytest.raises(DocumentValidationError):
        ExportOptions.from_dict({**asdict(base), "unknown": True})
    with pytest.raises(DocumentValidationError):
        ExportOptions.from_dict({**asdict(base), "format": "../txt"})
    with pytest.raises(DocumentValidationError):
        ExportOptions.from_dict({**asdict(base), "notes": 1})


def test_saved_human_transcript_summary_and_tasks_change_identity_without_originals(
    tmp_path,
):
    from tests.test_recording_effective_snapshot import save, seed

    store, session = seed(tmp_path)
    source = (session / "transcript.jsonl").read_bytes()
    before = render_export(store.snapshot_for_job("recording", 0), options("json"))
    save(store, payload={"text": "Durable human summary"})
    edited = render_export(store.snapshot_for_job("recording", 0), options("json"))
    assert edited.export_id != before.export_id
    assert json.loads(edited.content)["summary"] == "Durable human summary"
    store.finish_human_draft(
        "recording", intent_id="human-1-test", draft_sequence=1, cancel=True
    )
    doc = store.load_document("recording")
    save(
        store,
        sequence=2,
        intent="human-2-text",
        kind="transcript",
        payload={
            "edits": [
                {
                    "entry_id": "line_0",
                    "expected_digest": doc.entries[0].source_digest,
                    "text": "Durable transcript",
                }
            ]
        },
    )
    transcript = render_export(store.snapshot_for_job("recording", 0), options("json"))
    assert (
        transcript.export_id != before.export_id
        and "Durable transcript" in transcript.content.decode()
    )
    assert (session / "transcript.jsonl").read_bytes() == source


def test_participant_and_human_speaker_changes_affect_output_identity(tmp_path):
    from tests.test_participant_metadata import setup_recording
    from tests.test_recording_voice_assignments import assign, seed

    voice_root = tmp_path / "voices"
    voice_root.mkdir()
    store, _, _ = seed(voice_root)
    before = render_export(store.snapshot_for_job("recording", 0), options("json"))
    assign(store, name="Explicit owner")
    after = render_export(store.snapshot_for_job("recording", 1), options("json"))
    assert (
        before.export_id != after.export_id
        and "Explicit owner" in after.content.decode()
    )
    participant_root = tmp_path / "participants"
    participant_root.mkdir()
    session, metadata = setup_recording(participant_root)
    store = RecordingDocumentStore(participant_root)
    original = store.load_document(session.name)
    before = render_export(store.snapshot_for_job(session.name, 0), options("json"))
    store.update_participants(
        session.name,
        metadata,
        expected_revision=0,
        expected_source_sha256=original.source_sha256,
        mutation_id="organization",
    )
    after = render_export(store.snapshot_for_job(session.name, 1), options("json"))
    assert before.export_id != after.export_id
    assert json.loads(after.content)["participants"][0]["organization"] == "Example"


def test_shared_split_projection_omits_parent_and_removed_line(tmp_path):
    from scarecrow.live_speaker_labels import append_ops

    session = tmp_path / "split"
    session.mkdir()
    events = [
        {
            "type": "transcript",
            "source": "sys",
            "text": "first child second child",
            "words": [
                [0, 1, "first"],
                [1, 2, "child"],
                [2, 3, "second"],
                [3, 4, "child"],
            ],
        },
        {"type": "transcript", "source": "sys", "text": PRIVATE},
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in events)
    )
    append_ops(
        session,
        [
            {"op": "split", "entry_id": "line_0", "at_words": [2]},
            {"op": "exclude", "entry_id": "line_1"},
        ],
    )
    store = RecordingDocumentStore(tmp_path)
    snapshot = store.snapshot_for_job("split", 0)
    assert [row["entry_id"] for row in snapshot["effective_transcript"]] == [
        "line_0~1",
        "line_0~2",
    ]
    for format in ("md", "txt", "json"):
        text = render_export(snapshot, options(format)).content.decode()
        assert "first child" in text and "second child" in text
        assert "first child second child" not in text and PRIVATE not in text
    assert PRIVATE in (session / "transcript.jsonl").read_text()


def test_edited_split_text_is_never_replaced_by_original_word_pieces(tmp_path):
    from scarecrow.live_speaker_labels import append_ops
    from tests.test_recording_effective_snapshot import save

    session = tmp_path / "recording"
    session.mkdir()
    (session / "transcript.jsonl").write_text(
        json.dumps(
            {
                "type": "transcript",
                "source": "sys",
                "text": "original pieces",
                "words": [[0, 1, "original"], [1, 2, "pieces"]],
            }
        )
        + "\n"
    )
    append_ops(session, [{"op": "split", "entry_id": "line_0", "at_words": [1]}])
    store = RecordingDocumentStore(tmp_path)
    entry = store.load_document("recording").entries[0]
    save(
        store,
        kind="transcript",
        payload={
            "edits": [
                {
                    "entry_id": "line_0",
                    "expected_digest": entry.source_digest,
                    "text": "Human replacement",
                }
            ]
        },
    )
    text = render_export(
        store.snapshot_for_job("recording", 0), options("txt")
    ).content.decode()
    assert "Human replacement" in text and "original pieces" not in text
