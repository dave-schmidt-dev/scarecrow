"""Model-free effective document corrections and native split identity rules."""

from types import SimpleNamespace

import pytest

from scarecrow.live_summary_sections import _Line
from scarecrow.live_transcript_projection import (
    ProjectionDeferredError,
    project_document,
)
from tests.test_live_summary_activity import bound


def entry(identity="line_0", text="one two three", words=None, **kwargs):
    return SimpleNamespace(
        entry_id=identity,
        source="mic",
        entry_type="transcript",
        text=text,
        elapsed=10,
        words=words,
        is_deleted=False,
        **kwargs,
    )


def document(entries, conflict=False):
    return SimpleNamespace(
        entries=entries, has_conflict=conflict, correction_state_available=True
    )


def test_effective_edits_deletions_and_native_valid_split_ids_text_time():
    words = ((0.5, 1, "one"), (1, 2, "two"), (2, 3, "three"))
    changed = entry("edited", "corrected text", None)
    removed = entry("deleted", "must not summarize")
    removed.is_deleted = True
    ops = [
        {"op": "split", "entry_id": "line_0", "at_words": [1]},
        {"op": "assign", "entry_id": "line_0~2", "speaker_id": "ls:8", "scope": "turn"},
        {"op": "split", "entry_id": "edited", "at_words": [1]},
    ]
    result = project_document(document([entry(words=words), changed, removed]), ops)
    assert result.lines == (
        _Line("line_0~1", "mic", "one", 10.5),
        _Line("line_0~2", "mic", "two three", 11),
        _Line("edited", "mic", "corrected text", 10),
    )
    assert result.speakers["line_0~2"] == "ls:8"
    assert result.parents == {
        "line_0~1": "line_0",
        "line_0~2": "line_0",
        "edited": "edited",
    }


@pytest.mark.parametrize("boundaries", [[0], [3], [2, 1], [1, 1], [True]])
def test_invalid_split_falls_back_to_corrected_whole_entry(boundaries):
    words = ((0, 1, "one"), (1, 2, "two"), (2, 3, "three"))
    result = project_document(
        document([entry(words=words)]),
        [{"op": "split", "entry_id": "line_0", "at_words": boundaries}],
    )
    assert result.lines == (_Line("line_0", "mic", "one two three", 10),)


def test_conflicted_document_is_deferred_not_used():
    with pytest.raises(ProjectionDeferredError):
        project_document(document([entry()], conflict=True), [])


def test_scheduler_updates_pending_effective_edit_without_consuming_poison(tmp_path):
    scheduler, clock, _, _, events = bound(tmp_path)
    (tmp_path / "transcript.jsonl").write_text("{}\n")
    current = document([entry(text="original")])
    scheduler._document_provider = lambda _: current
    scheduler._poll_effective_document()
    assert scheduler._pending_lines[0].text == "original"
    current.entries[0].text = "corrected"
    (tmp_path / "recording_document.json").write_text("revision1")
    scheduler._poll_effective_document()
    assert scheduler._pending_lines[0].text == "corrected"
    current.has_conflict = True
    (tmp_path / "recording_document.json").write_text("revision22")
    scheduler._poll_effective_document()
    assert not scheduler._projection_ready
    assert not scheduler._trigger_ready()
    assert scheduler._content_failures == 0
    assert "transcript_projection_unavailable" in events[-1]["warnings"]
    current.has_conflict = False
    clock.advance(1)
    scheduler._poll_effective_document()
    assert scheduler._projection_ready


def test_undo_merge_reverts_placeholder_resolution(tmp_path):
    scheduler, _, _, _, _ = bound(tmp_path)
    scheduler._entries = [("line_0", "mic")]
    scheduler._speaker_ops = [
        {"op": "label", "speaker_id": "ls:1", "name": "Alice"},
        {"op": "label", "speaker_id": "ls:2", "name": "Bob"},
        {
            "op": "merge",
            "op_id": "merge1",
            "from_speaker_id": "ls:1",
            "into_speaker_id": "ls:2",
        },
        {"op": "undo", "target_op_id": "merge1"},
    ]
    names, canonical = scheduler._name_index()
    assert canonical("ls:1") == "ls:1"
    assert names[canonical("ls:1")] == "Alice"


def test_partial_tail_and_concurrent_document_change_defer_without_poison(tmp_path):
    scheduler, clock, _, _, _ = bound(tmp_path)
    path = tmp_path / "transcript.jsonl"
    path.write_text('{"type":"transcript"}')
    scheduler._document_provider = lambda _: document([entry()])
    scheduler._poll_effective_document()
    assert not scheduler._projection_ready
    assert scheduler._content_failures == 0
    path.write_text("{}\n")
    clock.advance(1)

    def mutating_provider(_):
        path.write_text("{}\n{}\n")
        return document([entry()])

    scheduler._document_provider = mutating_provider
    scheduler._poll_effective_document()
    assert not scheduler._projection_ready
    assert scheduler._pending_lines == []
    scheduler._document_provider = lambda _: document([entry()])
    clock.advance(1)
    scheduler._poll_effective_document()
    assert scheduler._projection_ready


def test_late_effective_snapshot_cannot_replace_new_session_queue(tmp_path):
    scheduler, _, _, _, _ = bound(tmp_path)
    (tmp_path / "transcript.jsonl").write_text("{}\n")

    def replacing_session(_):
        scheduler._generation += 1
        scheduler._pending_lines = [_Line("new", "mic", "New session", 0)]
        return document([entry(text="Obsolete snapshot")])

    scheduler._document_provider = replacing_session
    scheduler._poll_effective_document()
    assert scheduler._pending_lines == [_Line("new", "mic", "New session", 0)]


def test_effective_edit_split_and_speaker_changes_invalidate_window_revision(
    tmp_path, monkeypatch
):
    import scarecrow.live_transcript_format as module

    scheduler, _, _, _, _ = bound(tmp_path)
    scheduler._format_emit = lambda _: None
    (tmp_path / "transcript.jsonl").write_text("{}\n")
    current = document([entry(words=((0, 1, "one"), (1, 2, "two"), (2, 3, "three")))])
    scheduler._document_provider = lambda _: current
    calls = []
    original = module.windows
    monkeypatch.setattr(
        module,
        "windows",
        lambda *args, **kwargs: (calls.append(1), original(*args, **kwargs))[1],
    )
    scheduler._poll_effective_document()
    first = scheduler._format_windows()[0]["window_id"]
    for _ in range(10):
        scheduler._poll_effective_document()
        scheduler._format_reconcile()
        scheduler._format_candidate()
    assert len(calls) == 1
    current.entries[0].text = "human corrected"
    current.entries[0].words = None
    (tmp_path / "recording_document.json").write_text("revision1")
    scheduler._poll_effective_document()
    assert scheduler._format_windows()[0]["window_id"] != first
    assert len(calls) == 2
    current.entries[0].text = "one two three"
    current.entries[0].words = ((0, 1, "one"), (1, 2, "two"), (2, 3, "three"))
    scheduler._speaker_ops = [
        {"op": "split", "entry_id": "line_0", "at_words": [1]},
        {"op": "assign", "entry_id": "line_0~2", "speaker_id": "ls:8", "scope": "turn"},
    ]
    (tmp_path / "speaker_ops.jsonl").write_text("revision2")
    scheduler._poll_effective_document()
    changed = scheduler._format_windows()
    assert len(calls) == 3 and len(changed) == 2
    assert [window["members"][0]["entry_id"] for window in changed] == [
        "line_0~1",
        "line_0~2",
    ]
    assert changed[1]["members"][0]["speaker_id"] == "ls:8"
