"""A structural reply stops only its own request kind; the child keeps serving.

Synthetic transcripts and a scripted child only. Transport-budget exhaustion
and lifecycle instability stay session-wide.
"""

from __future__ import annotations

import json
import logging

from scarecrow.live_speaker_labels import JOURNAL_FILENAME
from scarecrow.live_summary_requests import MAX_TRANSPORT_ATTEMPTS, StructuralError
from scarecrow.live_summary_sections import _Line
from tests.test_live_summary import (
    FakeChild,
    batch,
    note_event,
    scheduler_for,
    sections,
    sidecar,
    start,
    wait_for,
    words,
)
from tests.test_live_summary_activity import bound
from tests.test_live_summary_annotations import output
from tests.test_summary_roster import B, C, _bind, _session, _tag, rebase_prompts


class KindChild:
    """Scripted child: a structural reply for chosen kinds, content otherwise."""

    pid = 43210

    def __init__(self, structural=(), transport: BaseException | None = None):
        self.structural = set(structural)
        self.transport = transport
        self.kinds: list[str] = []
        self.closed = False
        self.last_completion_metadata: dict = {}

    def generate_request(self, request, *, timeout, active_clock):
        if self.closed:
            raise EOFError("child killed")
        self.kinds.append(request.kind)
        if request.kind in self.structural:
            raise StructuralError("live summary grammar unavailable")
        if self.transport is not None:
            raise self.transport
        if request.kind == "annotation":
            return output("Send the deck.", "action_items")
        return json.dumps(batch(f"Summary {len(self.kinds)}."))

    def close(self) -> None:
        self.closed = True


def _bound(tmp_path, child):
    scheduler, clock, _, _, events = bound(tmp_path)
    spawned = []
    scheduler._spawn_fn = lambda _: spawned.append(child) or child
    return scheduler, clock, events, spawned


def _pend(scheduler, entry_id: str, text: str, source: str = "mic") -> None:
    line = _Line(entry_id, source, text, float(len(scheduler._all_lines)))
    scheduler._all_lines.append(line)
    scheduler._entries.append((entry_id, source))
    scheduler._pending_lines.append(line)
    scheduler._pending_words += len(text.split())


def _journal(directory, *ops) -> None:
    """Append already-normalized synthetic ops; ``read_ops`` still validates each."""
    with open(directory / JOURNAL_FILENAME, "a", encoding="utf-8") as handle:
        for op in ops:
            handle.write(json.dumps(op) + "\n")


def _label(identity: str, name: str, ts: float) -> dict:
    return {
        "op": "label",
        "op_id": f"label-{name}",
        "ts": ts,
        "speaker_id": identity,
        "name": name,
    }


def _assert_child_kept(scheduler, child, spawned, caplog) -> None:
    assert spawned == [child]  # zero respawns
    assert scheduler._child is child and not child.closed
    assert not scheduler._child_drops and not scheduler._child_failed
    assert "Live summary child dropped" not in caplog.text


def test_structural_context_rebase_keeps_the_child_and_later_summaries(
    tmp_path, caplog
):
    caplog.set_level(logging.WARNING)
    child = KindChild(structural={"context_rebase"})
    scheduler, _, _, spawned = _bound(tmp_path, child)
    prior = sections("[S:ls:mic]: The host asks a question.")
    prior["key_points"] = [{"id": "point-1", "text": "[S:ls:sys]: Old.", "t": 2.0}]
    scheduler._stored_state = prior
    scheduler._all_lines = [
        _Line("line-1", "mic", "How was the convention?", 1.0),
        _Line("line-2", "sys", "I met the organizers.", 2.0),
    ]
    scheduler._entries = [("line-1", "mic"), ("line-2", "sys")]
    scheduler._included_entries = {"line-1", "line-2"}
    _journal(
        tmp_path,
        _label("ls:mic", "AP", 1.0),
        _label("ls:sys", "Matt", 2.0),
    )
    scheduler._poll_speaker_ops()
    assert len(scheduler._speaker_ops) == 2
    scheduler._annotation_events = [
        note_event("Interview between AP and Matt.", "ctx", "CONTEXT")
    ]

    scheduler._update_display(scheduler._generation)

    assert child.kinds == ["context_rebase"]
    assert "context_rebase_unavailable" in scheduler._warnings
    assert scheduler._unavailable_kinds == {"context_rebase"}
    assert "kind=context_rebase" in caplog.text
    _assert_child_kept(scheduler, child, spawned, caplog)

    _pend(scheduler, "line-3", "We agreed on the budget for the spring tour.")
    scheduler._refresh_once(scheduler._generation)

    assert child.kinds == ["context_rebase", "summary"]  # no rebase retry
    assert scheduler._stored_state["overview"].endswith("Summary 2.")
    assert "line-3" in scheduler._included_entries
    assert "attribution_may_lag" not in scheduler._warnings

    # A merge folds the speaker of a summarized line; nothing can re-derive it.
    merge = {
        "op": "merge",
        "op_id": "merge-matt",
        "ts": 3.0,
        "from_speaker_id": "ls:sys",
        "into_speaker_id": "ls:mic",
    }
    _journal(tmp_path, merge)
    scheduler._poll_speaker_ops()
    assert scheduler._annotation_dirty
    scheduler._update_display(scheduler._generation)

    assert {"attribution_may_lag", "context_rebase_unavailable"} <= scheduler._warnings
    assert child.kinds == ["context_rebase", "summary"]
    assert not scheduler._annotation_dirty  # the held change does not re-arm
    _assert_child_kept(scheduler, child, spawned, caplog)


def test_structural_summary_reply_stops_only_the_summary(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    child = KindChild(structural={"summary"})
    scheduler, clock, events, spawned = _bound(tmp_path, child)
    scheduler._stored_state = sections("Kept history")
    _pend(scheduler, "line_0", words(80))

    scheduler._refresh_once(scheduler._generation)

    assert child.kinds == ["summary"]
    assert "summary_unavailable" in scheduler._warnings
    assert scheduler._composed_status() == "summary_unavailable"
    assert events[-1]["sections"]["overview"] == "Kept history"
    _assert_child_kept(scheduler, child, spawned, caplog)

    # Later lines never re-arm the summary; notes still run on the kept child.
    _pend(scheduler, "line_1", words(80))
    clock.advance(600)
    assert not scheduler._trigger_ready()
    scheduler._annotation_events = [note_event("Send the deck.", "task")]
    scheduler._annotation_dirty = True
    assert scheduler._trigger_ready()
    scheduler._refresh_once(scheduler._generation)

    assert child.kinds == ["summary", "annotation"]
    assert "annotations_unavailable" not in scheduler._warnings
    assert events[-1]["sections"]["action_items"][0]["text"] == "Send the deck."
    assert "summary_unavailable" in events[-1]["warnings"]
    _assert_child_kept(scheduler, child, spawned, caplog)


def test_structural_annotation_reply_stops_notes_but_not_the_summary(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    child = KindChild(structural={"annotation"})
    scheduler, _, events, spawned = _bound(tmp_path, child)
    scheduler._stored_state = sections("Kept history")
    scheduler._annotation_events = [
        note_event("Send the deck.", "a"),
        note_event("Book the venue.", "b"),
    ]

    scheduler._update_display(scheduler._generation)

    assert child.kinds == ["annotation"]  # the second note never reaches the child
    assert "annotations_stopped" in scheduler._warnings
    assert "annotations_unavailable" not in scheduler._warnings
    assert events[-1]["status"] == "annotations_stopped"
    assert not scheduler._annotation_dirty

    _pend(scheduler, "line_0", words(80))
    scheduler._refresh_once(scheduler._generation)

    assert child.kinds == ["annotation", "summary"]
    assert scheduler._stored_state["overview"].endswith("Summary 2.")
    _assert_child_kept(scheduler, child, spawned, caplog)


def test_exhausted_transport_budget_still_stops_every_kind(tmp_path):
    scheduler, _, _, _, _ = bound(tmp_path)
    children = []

    def spawn(_):
        children.append(KindChild(transport=EOFError("gone")))
        return children[-1]

    scheduler._spawn_fn = spawn
    _pend(scheduler, "line_0", "new words")
    for _ in range(MAX_TRANSPORT_ATTEMPTS):
        scheduler._refresh_once(scheduler._generation)

    assert scheduler._child_failed
    assert len(children) == MAX_TRANSPORT_ATTEMPTS
    assert all(child.closed for child in children)
    assert not scheduler._unavailable_kinds
    for kind in ("summary", "context_rebase", "annotation", None):
        assert scheduler._child_handle(kind) is None
    assert len(children) == MAX_TRANSPORT_ATTEMPTS
    assert not scheduler._trigger_ready()


def test_roster_move_while_rebase_is_unavailable_flags_lag_without_rebaselining(
    tmp_path,
):
    directory = _session(tmp_path, [(words(75), "sys")])
    _tag(directory, "line_0", B, "c:sys:1")
    child = FakeChild([json.dumps(batch(f"[S:{B}]: Opened"))])
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        wait_for(lambda: events)
        with scheduler._lock:
            scheduler._unavailable_kinds.add("context_rebase")
            baseline = scheduler._context_applied_evidence_signature
        _bind(directory, "c:sys:1", C, "line_0")
        wait_for(lambda: "attribution_may_lag" in sidecar(directory)["warnings"])
        with scheduler._lock:
            assert scheduler._context_applied_evidence_signature == baseline
        assert rebase_prompts(child) == []
        assert not child.closed and scheduler._child is child
    finally:
        scheduler.end()
