"""Synthetic local title contracts and real existing-owner public prompt boundary."""

import json
import threading
import unicodedata

import pytest

from scarecrow.recording_autoname import title_result
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from tests.test_archive_component_jobs import Child, finished, fixture
from tests.test_recording_document import _apply_current

DATE = {"title_contract": 1, "date": "2026-10-15"}


@pytest.mark.parametrize("title", ["Local Project Planning", "One Two Three Four Five"])
def test_bounded_title_and_frozen_date(title):
    assert (
        title_result(json.dumps({"title": title}), DATE)["display_title"]
        == "2026-10-15 " + title
    )


@pytest.mark.parametrize(
    "title",
    [
        "Two words",
        "one two three four five six",
        "one two\nthree",
        "one two\u200bthree",
        "one two\x1bthree",
        "one two\u202ethree",
        "one two/three",
        "one two\\three",
    ],
)
def test_invalid_model_title_is_rejected(title):
    with pytest.raises(ValueError):
        title_result(json.dumps({"title": title}), DATE)
    assert any(unicodedata.category(c).startswith("C") for c in title) or len(
        title.split()
    ) not in range(3, 6)


def submit(runtime, session, *, intent="title-fixture", guards=None):
    doc = runtime.document_store.load_document(session.name)
    snapshot = runtime.document_store.snapshot_for_job(session.name, doc.revision)
    guards = guards or {
        "expected_source_sha256": snapshot["source_digest"],
        "expected_projection_digest": snapshot.projection_digest,
    }
    return runtime.admit_archive_job(
        recording_id=session.name,
        expected_revision=doc.revision,
        intent_id=intent,
        kind="title",
        system="Title",
        template=DATE,
        **guards,
    )


@pytest.mark.parametrize("kind", ["title", "report"])
def test_real_archive_generic_child_receives_only_public_effective_projection(
    tmp_path, kind
):
    runtime, _capture, session = fixture(tmp_path)
    raw = [
        {"type": "transcript", "text": "PRIVATE_ORIGINAL", "source": "sys"},
        {"type": "transcript", "text": "PRIVATE_HIDDEN", "source": "sys"},
        {"type": "note", "tag": "CONTEXT", "text": "PRIVATE_CONTEXT"},
    ]
    session.joinpath("transcript.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in raw)
    )
    store = runtime.document_store
    _apply_current(
        store,
        session.name,
        mutation_id="public-edit",
        edits=[
            {"entry_id": "line_0", "text": "PUBLIC_EFFECTIVE_EDIT"},
            {"entry_id": "line_1", "text": "PRIVATE_HIDDEN", "is_deleted": True},
        ],
    )
    doc = store.load_document(session.name)
    from scarecrow.recording_document_projection import project_recording_document

    store.save_human_draft(
        session.name,
        kind="summary",
        payload={"text": "PUBLIC_SUMMARY_EDIT"},
        intent_id="human-1-private-draft-marker",
        draft_sequence=1,
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        expected_input_digest=project_recording_document(doc)["input_digest"],
    )
    calls = []

    class RecordingChild(Child):
        def generate(self, system, prompt, **kwargs):
            calls.append((system, prompt))
            return super().generate(system, prompt, **kwargs)

    child = RecordingChild(
        '{"title":"Local Project Planning"}' if kind == "title" else "Public report"
    )
    runtime._archive_model_child_factory = lambda *_: child
    try:
        if kind == "title":
            submit(runtime, session)
        else:
            runtime.admit_archive_job(
                recording_id=session.name,
                expected_revision=doc.revision,
                intent_id="title-fixture",
                kind="report",
                system="Report",
                template={"name": "generic"},
                user_initiated=True,
            )
        runtime.start_archive_job("title-fixture")
        status = finished(runtime, "title-fixture")
        assert status["state"] == "completed", status
        assert len(calls) == 1
        prompt = calls[0][1]
        assert "PUBLIC_EFFECTIVE_EDIT" in prompt and "PUBLIC_SUMMARY_EDIT" in prompt
        for marker in [
            "PRIVATE_ORIGINAL",
            "PRIVATE_HIDDEN",
            "PRIVATE_CONTEXT",
            "private-draft-marker",
            "history",
            "original_text",
            "source_digest",
            "human_draft",
        ]:
            assert marker not in prompt
        result = json.loads(
            session.joinpath("archive_jobs/title-fixture/result.json").read_text()
        )
        if kind == "title":
            assert (
                result["title"]["display_title"] == "2026-10-15 Local Project Planning"
            )
    finally:
        runtime.shutdown()


def mutate_journal(session):
    from scarecrow.live_speaker_labels import append_op

    append_op(
        session,
        {"op": "roster", "members": [{"id": "ls:1", "name": "Alice", "home": "sys"}]},
        entries=[],
    )


def test_title_preview_pair_rejects_same_revision_journal_change_before_admission(
    tmp_path,
):
    runtime, _capture, session = fixture(tmp_path)
    try:
        prior = runtime.document_store.snapshot_for_job(session.name, 0)
        mutate_journal(session)
        assert runtime.document_store.load_document(session.name).revision == 0
        with pytest.raises(ValueError, match="archive_requested_source_changed"):
            submit(
                runtime,
                session,
                guards={
                    "expected_source_sha256": prior["source_digest"],
                    "expected_projection_digest": prior.projection_digest,
                },
            )
    finally:
        runtime.shutdown()


def test_held_title_rejects_same_revision_journal_change_before_result(tmp_path):
    runtime, _capture, session = fixture(tmp_path)
    release = threading.Event()
    child = Child('{"title":"Local Project Planning"}', release)
    runtime._archive_model_child_factory = lambda *_: child
    try:
        submit(runtime, session)
        runtime.start_archive_job("title-fixture")
        assert child.entered.wait(2)
        mutate_journal(session)
        release.set()
        assert finished(runtime, "title-fixture")["state"] == "failed"
        assert not session.joinpath("archive_jobs/title-fixture/result.json").exists()
    finally:
        release.set()
        runtime.shutdown()


@pytest.mark.parametrize(
    "guards",
    [
        {},
        {"expected_source_sha256": "a" * 64},
        {"expected_source_sha256": "a" * 64, "expected_projection_digest": "bad"},
    ],
)
def test_typed_title_requires_both_valid_preview_guards(tmp_path, guards):
    runtime, _capture, session = fixture(tmp_path)
    try:
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.ARCHIVE_JOB_ADMIT,
                "guard",
                {
                    "recording_id": session.name,
                    "expected_revision": 0,
                    "intent_id": "title-guards",
                    "kind": "title",
                    "system": "Title",
                    "template": DATE,
                    **guards,
                },
            )
        )
        assert not response.ok
    finally:
        runtime.shutdown()
