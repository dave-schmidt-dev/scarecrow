"""Per-note provenance and independent revision-fenced contributions."""

import json
import re
from copy import deepcopy

from scarecrow.live_speaker_labels import append_op
from scarecrow.live_summary_annotations import compose
from scarecrow.live_summary_context import (
    CONTEXT_REBASE_INPUT_BYTES,
    fit_context_rebase_chunks,
    join_overview_segments,
    split_overview,
)
from scarecrow.live_summary_sections import (
    CONTEXT_REBASE_CONTINUATION_SYSTEM,
    CONTEXT_REBASE_SYSTEM,
    _Line,
    speaker_name_map,
)
from tests.test_live_summary import (
    FakeChild,
    append_event,
    delete_event,
    make_session,
    note_event,
    pass_a_prompts,
    scheduler_for,
    sections,
    start,
    transcript_event,
    wait_for,
    words,
)
from tests.test_live_summary_activity import bound


def output(text, section="key_points"):
    result = sections("")
    result[section] = [text]
    return json.dumps(result)


def rebase_output(overview, *, overview_speakers=(), rewrites=()):
    return json.dumps(
        {
            "overview": overview,
            "overview_speaker_ids": list(overview_speakers),
            "rewrites": list(rewrites),
        }
    )


def chunk_rebase_output(items, *, overview=None, overview_speakers=()):
    payload = {
        "rewrites": [
            {
                "id": item["id"],
                "section": item["section"],
                "text": f"Contextualized {item['text']}",
                "speaker_ids": ["ls:mic"],
            }
            for item in items
        ]
    }
    if overview is not None:
        payload["overview"] = overview
        payload["overview_speaker_ids"] = list(overview_speakers)
    return json.dumps(payload)


def speaker_label(identity, name, op_id):
    return {
        "op": "label",
        "op_id": op_id,
        "ts": "2026-10-11T00:00:00Z",
        "speaker_id": identity,
        "name": name,
    }


def test_summary_name_map_uses_only_explicit_human_labels(tmp_path):
    scheduler, _, _, _, _ = bound(tmp_path)
    scheduler._entries = [("line-1", "mic"), ("line-2", "sys")]
    names, canonical = scheduler._name_index()
    assert names == {}
    assert speaker_name_map(names, canonical) == {}

    scheduler._speaker_ops = [speaker_label("ls:mic", "AP", "label-ap")]
    names, canonical = scheduler._name_index()
    assert speaker_name_map(names, canonical) == {"ls:mic": "AP"}


def test_speaker_reassignment_rebases_with_the_changed_entry_evidence(tmp_path):
    prior = sections("[S:ls:mic]: The host asks a question.")
    prior["key_points"] = [
        {"id": "point-1", "text": "[S:ls:mic]: The host asks a question.", "t": 1.0}
    ]
    child = FakeChild(
        [
            rebase_output(
                "The guest answers the host's question.",
                overview_speakers=("ls:sys",),
                rewrites=(
                    {
                        "id": "point-1",
                        "section": "key_points",
                        "text": "The guest answers the host's question.",
                        "speaker_ids": ["ls:sys"],
                    },
                ),
            )
        ]
    )
    scheduler, _, _, _, events = bound(tmp_path, child)
    scheduler._session_dir = tmp_path
    scheduler._stored_state = prior
    scheduler._all_lines = [
        _Line("line-1", "mic", "Tell me about the interview.", 1.0),
        _Line("line-2", "sys", "I enjoyed the interview.", 2.0),
    ]
    scheduler._entries = [("line-1", "mic"), ("line-2", "sys")]
    scheduler._included_entries = {"line-1", "line-2"}
    scheduler._speaker_ops = [
        speaker_label("ls:mic", "AP", "label-ap"),
        speaker_label("ls:sys", "Matt", "label-matt"),
    ]
    scheduler._last_pass_a_name_map = {"ls:mic": "AP", "ls:sys": "Matt"}
    scheduler._update_display(scheduler._generation)
    scheduler._speaker_ops.append(
        {
            "op": "assign",
            "op_id": "assign-line-1",
            "ts": 2.0,
            "entry_id": "line-1",
            "speaker_id": "ls:sys",
            "scope": "turn",
        }
    )

    scheduler._update_display(scheduler._generation)

    assert len(child.prompts) == 1
    assert '"entry_id": "line-1"' in child.prompts[0][1]
    assert '"speaker_id": "ls:sys"' in child.prompts[0][1]
    assert scheduler._stored_state["key_points"][0]["text"] == (
        "[S:ls:sys]: The guest answers the host's question."
    )
    assert events[-1]["sections"]["key_points"][0] == {
        "id": "point-1",
        "text": "The guest answers the host's question.",
        "t": 1.0,
    }


def test_pass_a_prompt_uses_context_and_fold_names_but_not_tasks(tmp_path):
    directory = make_session(tmp_path)
    append_event(directory, note_event("SECRET_TASK_BODY"))
    append_event(
        directory,
        note_event("Interview between AP and Sam Author.", "context", tag="CONTEXT"),
    )
    append_event(directory, transcript_event(words(75)))
    append_event(directory, transcript_event("a short reply", source="sys"))
    append_op(directory, {"op": "label", "speaker_id": "ls:mic", "name": "Alice"})
    append_op(directory, {"op": "label", "speaker_id": "ls:sys", "name": "Matt"})
    child = FakeChild()
    scheduler, _ = scheduler_for(child)
    events = []
    start(scheduler, directory, events)
    try:
        wait_for(lambda: events)
        prompts = pass_a_prompts(child)
        assert prompts
        assert "SECRET_TASK_BODY" not in prompts[0]
        assert "Interview between AP and Sam Author." in prompts[0]
        assert "Alice" in prompts[0]
        assert "Matt" in prompts[0]
        assert "[S:ls:mic]" in prompts[0]
    finally:
        scheduler.end()


def edit(identity, text):
    return {
        "type": "annotation_update",
        "annotation_id": identity,
        "operation_id": f"edit:{text}",
        "text": text,
        "elapsed": 99,
    }


def test_add_edit_failed_replacement_delete_preserve_other_notes_and_history(tmp_path):
    child = FakeChild(
        [output("Note A"), output("Note B", "action_items"), "bad", "bad", "bad"]
    )
    scheduler, clock, _, _, events = bound(tmp_path, child)
    prior = sections("Original transcript")
    prior["decisions"] = [{"id": "original", "text": "Decision", "t": 12}]
    scheduler._stored_state = prior
    a, b = note_event("A", "a"), note_event("B", "b")
    a["elapsed"], b["elapsed"] = 20, 30
    scheduler._annotation_events = [a, b]
    scheduler._update_display(scheduler._generation)
    first = events[-1]["sections"]
    assert first["key_points"][0]["t"] == 20
    assert first["action_items"][0]["t"] == 30
    stable_b = first["action_items"][0]
    scheduler._update_display(scheduler._generation)
    assert len(child.prompts) == 2
    scheduler._annotation_events.append(edit("a", "Replacement A"))
    for _ in range(3):
        scheduler._update_display(scheduler._generation)
        clock.advance(10)
        assert events[-1]["sections"]["key_points"] == []
        assert events[-1]["sections"]["action_items"] == [stable_b]
        assert scheduler._stored_state == prior
    assert events[-1]["warnings"] == ["annotations_unavailable"]
    assert {
        s["annotation_id"]: s["status"] for s in events[-1]["annotation_status"]
    } == {"a": "failed", "b": "ok"}
    scheduler._update_display(scheduler._generation)
    assert len(child.prompts) == 5  # exhausted revision does not loop
    scheduler._annotation_events.append(delete_event("a"))
    scheduler._update_display(scheduler._generation)
    assert len(child.prompts) == 5
    assert events[-1]["warnings"] == []
    assert events[-1]["sections"]["action_items"] == [stable_b]
    assert events[-1]["sections"]["decisions"] == prior["decisions"]


def test_latest_revision_fences_old_inflight_note_and_uses_note_elapsed(tmp_path):
    scheduler, _, _, _, events = bound(tmp_path)
    note = note_event("Before", "a")
    note["elapsed"] = 7
    scheduler._annotation_events = [note]
    scheduler._stored_state = sections("History")

    class EditingChild(FakeChild):
        def generate(self, *args, **kwargs):
            scheduler._annotation_events.append(edit("a", "After"))
            return output("Obsolete")

    scheduler._child = EditingChild()
    scheduler._update_display(scheduler._generation)
    assert events[-1]["sections"]["key_points"] == []
    assert scheduler._annotation_dirty
    scheduler._child = FakeChild([output("Current")])
    scheduler._update_display(scheduler._generation)
    assert events[-1]["sections"]["key_points"][0]["text"] == "Current"
    assert events[-1]["sections"]["key_points"][0]["t"] == 7
    assert events[-1]["annotation_status"][0]["status"] == "ok"


def test_warnings_compose_and_note_failures_do_not_mask_other_flags(tmp_path):
    scheduler, _, _, _, events = bound(tmp_path, FakeChild(["bad"]))
    scheduler._warnings.update({"summary_gap", "attribution_may_lag"})
    scheduler._annotation_events = [note_event("Note", "a")]
    scheduler._stored_state = sections("History")
    scheduler._update_display(scheduler._generation)
    assert events[-1]["warnings"] == [
        "annotations_unavailable",
        "attribution_may_lag",
        "summary_gap",
    ]
    assert events[-1]["sections"]["overview"] == "History"


def test_context_rebase_rewrites_history_with_renameable_ids_and_keeps_task_overlay(
    tmp_path,
):
    point = {"id": "point-1", "text": "[S:ls:sys] Old point", "t": 17.0}
    prior = sections("Old overview")
    prior["key_points"] = [point]
    first = rebase_output(
        "An interview about a recent convention.",
        overview_speakers=("ls:mic", "ls:sys"),
        rewrites=(
            {
                "id": "point-1",
                "section": "key_points",
                "text": "The guest discusses attending the convention.",
                "speaker_ids": ["ls:sys"],
            },
        ),
    )
    child = FakeChild([first, output("Send the follow-up", "action_items")])
    scheduler, _, _, _, events = bound(tmp_path, child)
    scheduler._session_dir = tmp_path
    scheduler._stored_state = prior
    scheduler._all_lines = [
        _Line("line-1", "mic", "How was the convention?", 1.0),
        _Line("line-2", "sys", "I met the organizers.", 2.0),
    ]
    scheduler._entries = [("line-1", "mic"), ("line-2", "sys")]
    scheduler._included_entries = {"line-1", "line-2"}
    scheduler._speaker_ops = [
        speaker_label("ls:mic", "AP", "label-ap"),
        speaker_label("ls:sys", "Matt", "label-matt"),
    ]
    scheduler._annotation_events = [
        note_event("Interview between AP and Sam Author.", "ctx", "CONTEXT"),
        note_event("Send the follow-up.", "task", "TASK"),
    ]
    original_included = set(scheduler._included_entries)

    scheduler._update_display(scheduler._generation)

    assert child.prompts[0][0] == CONTEXT_REBASE_SYSTEM
    assert "Interview between AP and Sam Author." in child.prompts[0][1]
    assert "How was the convention?" in child.prompts[0][1]
    assert "I met the organizers." in child.prompts[0][1]
    assert "point-1" in child.prompts[0][1]
    assert '"text": "Old point"' in child.prompts[0][1]
    assert '"speaker_ids": ["ls:sys"]' in child.prompts[0][1]
    assert "[S:ls:sys]" not in child.prompts[0][1]
    assert (
        "Apply CONTEXT to the meaning in this overview segment" in child.prompts[0][1]
    )
    assert "The note establishes" not in events[-1]["sections"]["overview"]
    assert events[-1]["sections"]["overview"] == (
        "An interview about a recent convention."
    )
    assert events[-1]["sections"]["key_points"] == [
        {
            "id": "point-1",
            "text": "The guest discusses attending the convention.",
            "t": 17.0,
        }
    ]
    assert events[-1]["sections"]["action_items"][0]["text"] == ("Send the follow-up")
    assert scheduler._stored_state["overview"] == (
        "[S:ls:mic], [S:ls:sys]: An interview about a recent convention."
    )
    assert scheduler._stored_state["key_points"][0] == {
        "id": "point-1",
        "text": "[S:ls:sys]: The guest discusses attending the convention.",
        "t": 17.0,
    }
    assert scheduler._included_entries == original_included

    scheduler._speaker_ops.append(speaker_label("ls:mic", "Alex", "label-alex"))
    child.responses.append(
        rebase_output(
            "An interview about a recent convention.",
            overview_speakers=("ls:mic", "ls:sys"),
            rewrites=(
                {
                    "id": "point-1",
                    "section": "key_points",
                    "text": "The guest discusses attending the convention.",
                    "speaker_ids": ["ls:sys"],
                },
            ),
        )
    )
    scheduler._update_display(scheduler._generation)

    assert (
        len([prompt for prompt in child.prompts if prompt[0] == CONTEXT_REBASE_SYSTEM])
        == 2
    )
    assert events[-1]["sections"]["overview"] == (
        "An interview about a recent convention."
    )
    assert events[-1]["sections"]["key_points"][0] == {
        "id": "point-1",
        "text": "The guest discusses attending the convention.",
        "t": 17.0,
    }
    assert scheduler._stored_state["key_points"][0]["text"] == (
        "[S:ls:sys]: The guest discusses attending the convention."
    )
    assert scheduler._stored_state["overview"].startswith("[S:ls:mic]")
    assert scheduler._stored_state["key_points"][0]["t"] == 17.0
    assert events[-1]["sections"]["action_items"][0]["text"] == ("Send the follow-up")


def test_context_rebase_apply_preserves_possessive_marker_through_rename(tmp_path):
    for label, apostrophe in (("straight", "'"), ("curly", "\u2019")):
        run_dir = tmp_path / label
        run_dir.mkdir()
        rewritten_text = f"{apostrophe}s plan is ready."

        def rebase(text=rewritten_text):
            return rebase_output(
                "Synthetic revised overview.",
                rewrites=(
                    {
                        "id": "point-1",
                        "section": "key_points",
                        "text": text,
                        "speaker_ids": ["ls:mic"],
                    },
                ),
            )

        child = FakeChild([rebase(), rebase()])
        scheduler, _, _, _, events = bound(run_dir, child)
        prior = sections("Prior overview.")
        prior["key_points"] = [
            {
                "id": "point-1",
                "text": f"[S:ls:mic]{apostrophe}s plan was discussed.",
                "t": 17.0,
            }
        ]
        scheduler._stored_state = prior
        scheduler._all_lines = [_Line("line-1", "mic", "Synthetic transcript.", 1.0)]
        scheduler._entries = [("line-1", "mic")]
        scheduler._included_entries = {"line-1"}
        scheduler._speaker_ops = [speaker_label("ls:mic", "Avery", "label-avery")]
        scheduler._annotation_events = [
            note_event("Synthetic context", "ctx", "CONTEXT")
        ]

        scheduler._update_display(scheduler._generation)

        canonical = f"[S:ls:mic]{apostrophe}s plan is ready."
        assert child.prompts[0][0] == CONTEXT_REBASE_SYSTEM
        assert f'"text": "{apostrophe}s plan was discussed."' in child.prompts[0][1]
        assert '"speaker_ids": ["ls:mic"]' in child.prompts[0][1]
        assert scheduler._stored_state["key_points"][0]["text"] == canonical
        assert events[-1]["sections"]["key_points"][0]["text"] == (
            f"Avery{apostrophe}s plan is ready."
        )

        scheduler._speaker_ops.append(speaker_label("ls:mic", "Blake", "label-blake"))
        scheduler._update_display(scheduler._generation)

        assert len(child.prompts) == 2
        assert scheduler._stored_state["key_points"][0]["text"] == canonical
        assert events[-1]["sections"]["key_points"][0]["text"] == (
            f"Blake{apostrophe}s plan is ready."
        )


def test_stale_context_rebase_is_discarded_after_context_edit(tmp_path):
    scheduler, _, _, _, events = bound(tmp_path)
    scheduler._session_dir = tmp_path
    prior = sections("Keep this overview")
    prior["key_points"] = [{"id": "point-1", "text": "Keep this point", "t": 8.0}]
    scheduler._stored_state = deepcopy(prior)
    scheduler._all_lines = [_Line("line-1", "mic", "Synthetic transcript.", 1.0)]
    scheduler._entries = [("line-1", "mic")]
    scheduler._included_entries = {"line-1"}
    scheduler._speaker_ops = [speaker_label("ls:mic", "AP", "label-ap")]
    scheduler._annotation_events = [note_event("Old context", "ctx", "CONTEXT")]

    class EditingChild(FakeChild):
        def generate(self, *args, **kwargs):
            scheduler._annotation_events[0]["text"] = "New context"
            scheduler._speaker_ops.append(speaker_label("ls:mic", "Alex", "label-alex"))
            return rebase_output("Obsolete overview", overview_speakers=("ls:mic",))

    scheduler._child = EditingChild()
    scheduler._update_display(scheduler._generation)
    assert scheduler._stored_state == prior
    assert scheduler._annotation_dirty
    assert "Obsolete overview" not in events[-1]["sections"]["overview"]

    current_child = FakeChild(
        [rebase_output("Current context-aware overview", overview_speakers=("ls:mic",))]
    )
    scheduler._child = current_child
    scheduler._update_display(scheduler._generation)
    assert scheduler._stored_state["overview"] == (
        "[S:ls:mic]: Current context-aware overview"
    )
    assert events[-1]["sections"]["overview"] == ("Current context-aware overview")
    assert "New context" in current_child.prompts[0][1]
    assert '"ls:mic": "Alex"' in current_child.prompts[0][1]


def test_context_rebase_chunks_long_history_and_keeps_live_append(tmp_path):
    history = sections("Interview overview from the complete conversation")
    history["key_points"] = [
        {"id": f"point-{index}", "text": f"Old point {index}", "t": float(index)}
        for index in range(50)
    ]
    rows = [
        _Line(f"line-{index}", "mic", f"Synthetic line {index}.", float(index))
        for index in range(80)
    ]
    chunks = [
        history["key_points"][offset : offset + 12]
        for offset in range(0, len(history["key_points"]), 12)
    ]
    responses = [
        chunk_rebase_output(
            [{"id": item["id"], "section": "key_points", **item} for item in chunk],
            overview="An interview with two participants.",
            overview_speakers=("ls:mic",),
        )
        if index == 0
        else chunk_rebase_output(
            [{"id": item["id"], "section": "key_points", **item} for item in chunk]
        )
        for index, chunk in enumerate(chunks)
    ]
    child = FakeChild(responses)
    scheduler, _, _, _, events = bound(tmp_path, child)
    scheduler._session_dir = tmp_path
    scheduler._stored_state = deepcopy(history)
    scheduler._all_lines = list(rows)
    scheduler._entries = [(row.entry_id, row.source) for row in rows]
    scheduler._included_entries = {row.entry_id for row in rows}
    scheduler._speaker_ops = [speaker_label("ls:mic", "AP", "label-ap")]
    scheduler._annotation_events = [
        note_event("Two-person AP interview.", "ctx", "CONTEXT")
    ]

    scheduler._update_display(scheduler._generation)

    prompts = [prompt for prompt in child.prompts if prompt[0] == CONTEXT_REBASE_SYSTEM]
    continuations = [
        prompt
        for prompt in child.prompts
        if "Continue the active bounded context rebase" in prompt[0]
    ]
    assert len(prompts) == 1
    assert len(continuations) == 3
    assert "Synthetic line 79." in prompts[0][1]
    assert "Synthetic line 0." not in prompts[0][1]
    assert "all 50 existing summary item IDs" in prompts[0][1]
    assert scheduler._context_rebase_job["next_index"] == 4
    assert scheduler._annotation_dirty
    assert scheduler._stored_state == history  # staged chunks are not exposed early
    assert any(
        event.get("activity_only")
        and {row["status"] for row in event.get("annotation_status", [])} == {"running"}
        for event in events
    )

    appended_line = _Line("line-80", "mic", "Synthetic live append.", 80.0)
    scheduler._all_lines.append(appended_line)
    scheduler._entries.append((appended_line.entry_id, appended_line.source))
    scheduler._pending_lines = [appended_line]
    child.responses.insert(
        0,
        json.dumps(
            {
                "overview_add": "New live topic",
                "key_points": ["Newly appended point"],
                "decisions": [],
                "action_items": [],
                "open_questions": [],
            }
        ),
    )
    assert scheduler._run_pass_a(
        scheduler._generation, scheduler._stored_state, [appended_line]
    )
    assert scheduler._context_rebase_job["next_index"] == 4

    scheduler._update_display(scheduler._generation)

    context_prompts = [
        prompt
        for prompt in child.prompts
        if prompt[0] in {CONTEXT_REBASE_SYSTEM, CONTEXT_REBASE_CONTINUATION_SYSTEM}
    ]
    assert len(context_prompts) == 5
    assert scheduler._context_rebase_job is None
    assert len(scheduler._stored_state["key_points"]) == 51
    assert [item["t"] for item in scheduler._stored_state["key_points"][:50]] == [
        float(index) for index in range(50)
    ]
    assert scheduler._stored_state["key_points"][0]["text"].startswith(
        "[S:ls:mic]: Contextualized"
    )
    assert scheduler._stored_state["key_points"][-1]["text"] == ("Newly appended point")
    assert scheduler._stored_state["overview"].endswith("New live topic")
    assert scheduler._stored_state["overview"] == (
        "[S:ls:mic]: An interview with two participants. New live topic"
    )
    assert events[-1]["sections"]["overview"] == (
        "An interview with two participants. New live topic"
    )
    assert events[-1]["sections"]["key_points"][-1]["text"] == ("Newly appended point")


def test_long_overview_rebase_covers_all_segments_and_preserves_live_suffix(tmp_path):
    overview = (
        "BEGIN_FACT: AP opens the two-person interview. "
        + "Repeated background detail remains represented. " * 360
        + "MIDDLE_FACT: Matt describes the central event. "
        + "Additional discussion remains part of the summary. " * 260
        + "END_FACT: AP asks Matt about the final outcome."
    )
    assert len(overview.encode("utf-8")) > 16_384
    history = sections(overview)
    history["key_points"] = [
        {"id": f"unicode-{index}", "text": "🙂" * 240, "t": float(index)}
        for index in range(12)
    ]
    rows = [
        _Line(f"evidence-{index}", "mic", f"Synthetic evidence {index}.", index)
        for index in range(80)
    ]
    scheduler, _, _, _, events = bound(tmp_path)
    scheduler._session_dir = tmp_path
    scheduler._stored_state = deepcopy(history)
    scheduler._all_lines = list(rows)
    scheduler._entries = [(row.entry_id, row.source) for row in rows]
    scheduler._included_entries = {row.entry_id for row in rows}
    scheduler._speaker_ops = [
        speaker_label("ls:mic", "AP", "label-ap"),
        speaker_label("ls:sys", "Matt", "label-matt"),
    ]
    scheduler._annotation_events = [
        note_event("A two-person interview with AP and Matt.", "ctx", "CONTEXT")
    ]

    _, plan, exceeds_budget = scheduler._context_rebase_snapshot()
    assert plan is not None and not exceeds_budget
    assert fit_context_rebase_chunks(plan)
    item_chunks = [chunk for chunk in plan["chunks"] if chunk.get("items")]
    assert len(item_chunks) > 1  # UTF-8 byte costs split the old 12-item batch.
    responses = []
    for chunk in plan["chunks"]:
        rewrites = [
            {
                "id": item["id"],
                "section": item["section"],
                "text": item["text"],
                "speaker_ids": [],
            }
            for item in chunk.get("items", [])
        ]
        response = {"rewrites": rewrites}
        if "overview_index" in chunk:
            segment = chunk["overview_text"].strip()
            if chunk["overview_index"] == 0:
                segment = f"Interview between AP and Matt. {segment}"
            response["overview"] = segment
            response["overview_speaker_ids"] = (
                ["ls:mic", "ls:sys"] if chunk["overview_index"] == 0 else []
            )
        responses.append(json.dumps(response, ensure_ascii=False))
    child = FakeChild(responses)
    scheduler._child = child

    scheduler._update_display(scheduler._generation)

    assert scheduler._context_rebase_job is not None
    assert scheduler._context_rebase_job["next_index"] == 4
    assert scheduler._stored_state == history  # Nothing is exposed before every chunk.
    assert scheduler.activity_snapshot()["annotation_status"] == [{"status": "running"}]
    assert (
        max(
            len(system.encode("utf-8")) + len(prompt.encode("utf-8"))
            for system, prompt in child.prompts
        )
        <= CONTEXT_REBASE_INPUT_BYTES
    )
    assert all("MIDDLE_FACT" not in prompt for _, prompt in child.prompts[:4])

    appended = _Line("live-append", "mic", "Synthetic new live detail.", 81.0)
    scheduler._all_lines.append(appended)
    scheduler._entries.append((appended.entry_id, appended.source))
    scheduler._pending_lines = [appended]
    child.responses.insert(
        0,
        json.dumps(
            {
                "overview_add": "Live suffix",
                "key_points": ["Appended live item"],
                "decisions": [],
                "action_items": [],
                "open_questions": [],
            }
        ),
    )
    assert scheduler._run_pass_a(scheduler._generation, history, [appended])

    rounds = 0
    while scheduler._context_rebase_job is not None:
        before = len(child.prompts)
        scheduler._update_display(scheduler._generation)
        assert len(child.prompts) - before <= 4
        rounds += 1
        assert rounds < 20

    overview_prompts = [
        (system, prompt)
        for system, prompt in child.prompts
        if "Rewrite overview segment" in prompt
    ]
    seen = {
        int(match.group(1))
        for _, prompt in overview_prompts
        if (match := re.search(r"overview segment (\d+) of", prompt))
    }
    assert seen == set(range(1, len(split_overview(overview)) + 1))
    assert len(overview_prompts) > 1
    assert all(system == CONTEXT_REBASE_SYSTEM for system, _ in overview_prompts)
    second_segment = next(
        system
        for system, prompt in overview_prompts
        if "overview segment 2 of" in prompt
    )
    assert second_segment == CONTEXT_REBASE_SYSTEM
    item_only_prompts = [
        (system, prompt)
        for system, prompt in child.prompts
        if "Rewrite only the " in prompt
    ]
    assert item_only_prompts
    assert all(
        system == CONTEXT_REBASE_CONTINUATION_SYSTEM for system, _ in item_only_prompts
    )
    assert any("🙂" in prompt for _, prompt in item_only_prompts)
    assert all(
        len(system.encode("utf-8")) + len(prompt.encode("utf-8"))
        <= CONTEXT_REBASE_INPUT_BYTES
        for system, prompt in child.prompts
    )
    final = scheduler._stored_state["overview"]
    assert "BEGIN_FACT: AP opens the two-person interview." in final
    assert "MIDDLE_FACT: Matt describes the central event." in final
    assert "END_FACT: AP asks Matt about the final outcome." in final
    assert final.endswith("Live suffix")
    assert join_overview_segments(["first.", "Second"]) == "first. Second"
    assert scheduler._stored_state["key_points"][-1]["text"] == "Appended live item"
    assert [item["t"] for item in scheduler._stored_state["key_points"][:12]] == [
        float(index) for index in range(12)
    ]
    prefix = "[S:ls:mic], [S:ls:sys]: "
    assert final.startswith(prefix)
    assert events[-1]["sections"]["overview"] == final.removeprefix(prefix)


def test_compose_does_not_repeat_an_echoed_overview_sentence():
    stored = {"overview": "Kickoff with the team.  Budget was approved."}
    echo = {
        "n": {
            "sections": {
                "overview": "kickoff with the team. budget   was approved. "
                "A new vendor was added.",
            }
        }
    }
    assert compose(stored, echo)["overview"] == (
        "Kickoff with the team.  Budget was approved. A new vendor was added."
    )
    again = {"m": {"sections": {"overview": "Budget was approved."}}}
    assert compose(stored, again)["overview"] == stored["overview"]
    assert compose({"overview": ""}, again)["overview"] == "Budget was approved."


def test_compose_drops_note_items_that_echo_shown_points():
    """A note's pass B output can echo the summary it was shown (2026-12-21)."""
    stored = {
        "overview": "",
        "key_points": [
            {"text": "Final edits are due today.", "t": 0.0, "id": "a"},
            {"text": "[S:ls:3]: Vendor replies are slow.", "t": 45.0, "id": "b"},
        ],
        "decisions": [],
        "action_items": [],
        "open_questions": [{"text": "Why is the case late?", "t": 0.0, "id": "q"}],
    }
    note = {
        "n": {
            "sections": {
                "key_points": [
                    {"text": "final edits are due today", "t": 29.0, "id": "n1"},
                    {"text": "Vendor replies are slow.", "t": 29.0, "id": "n2"},
                    {
                        "text": "[S:ls:4]: Vendor replies are slow.",
                        "t": 29.0,
                        "id": "n3",
                    },
                    {"text": "The audit starts Monday.", "t": 29.0, "id": "n4"},
                ],
                "open_questions": [
                    {"text": "Why is the case late?", "t": 29.0, "id": "n5"}
                ],
            }
        },
        "m": {
            "sections": {
                "key_points": [{"text": "The audit starts Monday.", "t": 40.0}]
            }
        },
    }
    shown = compose(stored, note)
    assert [item["id"] for item in shown["key_points"]] == ["a", "b", "n3", "n4"]
    assert [item["id"] for item in shown["open_questions"]] == ["q"]
