"""Review preserves exact generated identity without prose-based inheritance."""

import copy
import json
from types import SimpleNamespace

import pytest

from scarecrow.pipeline import review_version
from scarecrow.review_rows import parse_review_value, settle_rows
from scarecrow.rich_transcript.review_items import generated_rows
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.versions import read_summary_version
from tests.test_rich_transcript_generation import RichOwner, item
from tests.test_summary_requests import FakeCompletion, fake_pdf, synthetic


def case(root, *, tasks=2, note=None):
    store, session, job = synthetic(root)
    (session / "transcript.jsonl").write_text(
        json.dumps({"type": "transcript", "text": "raw fixture"}) + "\n"
    )
    if note:
        with (session / "transcript.jsonl").open("a") as handle:
            handle.write(
                json.dumps({"type": "note", "tag": "TASK", "text": note}) + "\n"
            )
    admission = admit_generation(
        store, session.name, 0, job, admission_id="review-rich", context_budget=4096
    )
    rows = [item("fact")]
    for i in range(tasks):
        rows.append(
            item(
                f"task{i}",
                "task",
                f"Send the *deck* {i}.",
                "action_items",
                owner="Sam",
                done=bool(i),
            )
        )
    owner = RichOwner(FakeCompletion(outputs=[json.dumps({"items": rows})]))
    outcome = generate_summary_version(
        store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
    )
    assert outcome.code == "ok"
    path = session / "summary_versions/review-rich/summary.md"
    return store, session, admission, owner, path


def review(store, admission, owner, path, answer):
    def decide(*args, **kwargs):
        value = answer(kwargs["context"]) if callable(answer) else answer
        return (
            None
            if value is None
            else SimpleNamespace(accepted=True, value=value, note=None)
        )

    return review_version(
        store, admission, owner, path, request_decision=decide, pdf_adapter=fake_pdf
    )


@pytest.mark.parametrize(
    "answer", [{"action": "accept"}, {"action": "accept", "tasks": None}, None]
)
def test_untouched_accept_and_timeout_keep_original_citations_and_ids(tmp_path, answer):
    store, session, admission, owner, path = case(tmp_path)
    original = path.read_bytes()
    rows = generated_rows(path)
    assert all(row["item_id"] and row["item_binding"] for row in rows)
    final = review(store, admission, owner, path, answer)
    assert final == path and path.read_bytes() == original
    assert len(owner.llm.calls) == 1
    assert (path.parent / "citations.json").exists()
    receipt = json.loads((session / "task_review.json").read_bytes())
    if answer is not None:
        assert [row["item_id"] for row in receipt["tasks"]] == [
            row["item_id"] for row in rows
        ]
        assert [row["done"] for row in receipt["tasks"]] == [False, True]
    else:
        assert receipt["review_timed_out"] and "tasks" not in receipt


def test_explicit_exact_rows_keep_ids_and_avoid_formatting_child(tmp_path):
    store, _session, admission, owner, path = case(tmp_path)
    final = review(
        store,
        admission,
        owner,
        path,
        lambda context: {"action": "accept", "tasks": context["tasks"]},
    )
    assert final == path
    assert generated_rows(final) == generated_rows(path)


@pytest.mark.parametrize(
    "field", ["text", "owner", "done", "kind", "section", "item_id", "item_binding"]
)
def test_any_changed_field_or_binding_drops_identity_even_if_text_matches(
    tmp_path, field
):
    *_, path = case(tmp_path)
    current = generated_rows(path)
    row = copy.deepcopy(current[0])
    row[field] = {
        "text": "Changed",
        "owner": "Other",
        "done": True,
        "kind": "claim",
        "section": "summary",
        "item_id": "other",
        "item_binding": {},
    }[field]
    answer = parse_review_value({"action": "accept", "tasks": [row]}, current=current)
    assert "item_id" not in answer.tasks[0]
    # A legacy/native row without explicit IDs never inherits them by its prose.
    plain = parse_review_value(
        {
            "action": "accept",
            "tasks": [{"text": current[0]["text"], "owner": current[0]["owner"]}],
        },
        current=current,
    )
    assert "item_id" not in plain.tasks[0]


def test_reorder_explicit_ids_survive_rows_but_real_child_is_uncited(tmp_path):
    store, session, admission, owner, path = case(tmp_path)
    original_rows = generated_rows(path)
    answer = parse_review_value(
        {"action": "accept", "tasks": list(reversed(original_rows))},
        current=original_rows,
    )
    assert [row["item_id"] for row in answer.tasks] == [
        row["item_id"] for row in reversed(original_rows)
    ]
    final = review(
        store,
        admission,
        owner,
        path,
        {"action": "accept", "tasks": list(reversed(original_rows))},
    )
    assert final != path
    child = read_summary_version(session, final.parent.name)
    assert (
        child.manifest["origin"] == "human"
        and "citations.json" not in child.manifest["artifacts"]
    )
    assert generated_rows(final) is None
    assert "- [x] (Sam) Send the *deck* 1." in child.summary
    assert (path.parent / "citations.json").exists()


def test_dedup_and_name_rewrite_clear_retention_proof(tmp_path):
    *_, path = case(tmp_path)
    rows = generated_rows(path)
    settled, _ = settle_rows([rows[0], dict(rows[0])], body="", roster=[], notes=[])
    assert len(settled) == 1 and "item_id" not in settled[0]
    changed = copy.deepcopy(rows[0])
    changed["text"] = "Send it to Aldermoor"
    settled, _ = settle_rows(
        [changed],
        body=(
            "The plan from Alderwood was reviewed, "
            "and the budget from Alderwood was approved."
        ),
        roster=[],
        notes=[],
    )
    assert "Alderwood" in settled[0]["text"] and "item_id" not in settled[0]


def test_human_body_revision_is_uncited_even_with_retained_task_ids(tmp_path):
    store, session, admission, owner, path = case(tmp_path)
    final = review(
        store,
        admission,
        owner,
        path,
        {
            "action": "accept",
            "summary": "## Summary\nHuman body.\n\n## Key Points\n- Kept.",
        },
    )
    child = read_summary_version(session, final.parent.name)
    assert (
        child.manifest["origin"] == "human"
        and "citations.json" not in child.manifest["artifacts"]
    )
    assert generated_rows(final) is None and len(owner.llm.calls) == 1


def test_untouched_spacing_is_not_an_edit_and_done_types_are_strict(tmp_path):
    *_, path = case(tmp_path)
    row = generated_rows(path)[0]
    row = {**row, "text": "Send  the *deck*."}
    settled, _ = settle_rows([row], body="", roster=[], notes=[])
    assert settled == [row]
    assert (
        parse_review_value(
            {"action": "accept", "tasks": [{**row, "done": 0}]}, current=[row]
        )
        is None
    )


def test_matching_explicit_note_does_not_reorder_generated_items(tmp_path):
    store, _session, admission, owner, path = case(
        tmp_path, note="(Sam) Send the *deck* 1."
    )
    final = review(store, admission, owner, path, {"action": "accept", "tasks": None})
    assert final == path
    assert [row["done"] for row in generated_rows(final)] == [False, True]
