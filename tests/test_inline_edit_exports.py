"""Export and report effects of inline edits: done tasks and cancelled drafts."""

import json

import pytest

from scarecrow.report_summary_source import selected_summary_path
from tests.test_human_summary_compose import md
from tests.test_recording_effective_snapshot import save, seal, seed
from tests.test_recording_export import fixture_snapshot, frozen, options, render_export

DONE_SUMMARY = (
    "Human summary.\n\n## Action Items\n- [x] Reviewed task\n- [ ] Open task\n"
)


def _with_done():
    value = fixture_snapshot().to_dict()
    value.update(summary_text=DONE_SUMMARY, tasks=["Reviewed task", "Open task"])
    return frozen(value)


def _tasks_section(text):
    return text.split("## Tasks\n\n", 1)[1].split("\n\n", 1)[0]


def test_markdown_export_checks_done_tasks():
    text = render_export(_with_done(), options("md")).content.decode()
    assert _tasks_section(text) == "- [x] Reviewed task\n- [ ] Open task"
    assert (
        render_export(_with_done(), options("txt"))
        .content.decode()
        .count("- Reviewed task")
    )


def test_done_state_binds_json_and_identity_only_when_a_task_is_done():
    done = render_export(_with_done(), options("json"))
    assert json.loads(done.content)["tasks_done"] == [0]
    value = _with_done().to_dict()
    value["summary_text"] = DONE_SUMMARY.replace("[x]", "[ ]")
    open_only = render_export(frozen(value), options("json"))
    assert "tasks_done" not in json.loads(open_only.content)
    assert done.export_id != open_only.export_id
    # Without tasks in the export, done state is not public content.
    assert "tasks_done" not in json.loads(
        render_export(_with_done(), options("json", tasks=False)).content
    )


def test_sealed_task_rows_keep_done_in_markdown_before_and_after_seal(tmp_path):
    store, _session = seed(tmp_path)
    save(store, kind="tasks", payload={"tasks": ["Ship it", "Call Avery"], "done": [1]})
    before = md(store.snapshot_for_job("recording", 0)).content.decode()
    seal(store)
    after = md(store.snapshot_for_job("recording", 1)).content.decode()
    assert _tasks_section(before) == "- [ ] Ship it\n- [x] Call Avery"
    assert after == before


@pytest.mark.parametrize(
    ("kind", "payload"),
    [("summary", {"text": "Cancelled words"}), ("tasks", {"tasks": ["Gone"]})],
)
def test_cancelled_draft_leaves_export_and_report_unchanged(tmp_path, kind, payload):
    store, session = seed(tmp_path)
    baseline = md(store.snapshot_for_job("recording", 0)).content
    report_path = selected_summary_path(session)
    report_text = report_path.read_bytes()
    save(store, kind=kind, payload=payload)
    assert md(store.snapshot_for_job("recording", 0)).content != baseline
    assert seal(store, cancel=True)["state"] == "cancelled"
    doc = store.load_document("recording")
    assert doc.revision == 0
    assert not doc.summary_selection
    assert md(store.snapshot_for_job("recording", 0)).content == baseline
    assert selected_summary_path(session) == report_path
    assert report_path.read_bytes() == report_text
    assert not (session / "summary_versions").exists() or not any(
        (session / "summary_versions").iterdir()
    )


@pytest.mark.parametrize(
    ("kind", "payload"),
    [("summary", {"text": "Sealed words"}), ("tasks", {"tasks": ["New task"]})],
)
def test_undo_of_a_sealed_summary_or_task_edit_reverts_the_selection(
    tmp_path, kind, payload
):
    store, session = seed(tmp_path)
    baseline = md(store.snapshot_for_job("recording", 0)).content
    report_text = selected_summary_path(session).read_bytes()
    save(store, kind=kind, payload=payload)
    seal(store)
    doc = store.load_document("recording")
    assert doc.summary_selection["version_id"] == "human-1-test"
    store.undo(
        "recording",
        mutation_id="undo",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
    )
    undone = store.load_document("recording")
    assert not undone.summary_selection.get("version_id")
    assert md(store.snapshot_for_job("recording", undone.revision)).content == baseline
    assert selected_summary_path(session).read_bytes() == report_text
