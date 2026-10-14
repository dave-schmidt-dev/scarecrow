"""Selected-input staleness fences for live-summary Pass A."""

from __future__ import annotations

import json
import logging
import threading
import time

import pytest

from scarecrow.live_speaker_labels import validate_op
from scarecrow.live_speaker_roster import roster_op_from_names
from scarecrow.live_summary_sections import _Line
from tests.test_live_summary import FakeChild, batch, note_event
from tests.test_live_summary_activity import bound

SELECTED_ENTRY_ID = "synthetic-entry-001"


def _detect(entry_id, speaker_id, *, name=None, cluster=None):
    op = {
        "op": "detect",
        "entry_id": entry_id,
        "speaker_id": speaker_id,
        "confidence": 0.9,
    }
    if name is not None:
        op["name"] = name
    if cluster is not None:
        op["cluster"] = cluster
    return validate_op(op)


def _label(speaker_id, name):
    return validate_op({"op": "label", "speaker_id": speaker_id, "name": name})


def _run_blocked_pass(scheduler, child, mutate, caplog):
    result = []
    errors = []
    started = threading.Event()
    original_generate = child.generate

    def generate(*args, **kwargs):
        started.set()
        return original_generate(*args, **kwargs)

    child.generate = generate
    generation = scheduler._generation

    def run():
        try:
            result.append(
                scheduler._run_pass_a(
                    generation, scheduler._stored_state, list(scheduler._pending_lines)
                )
            )
        except Exception as exc:  # surfaced on the test thread
            errors.append(exc)

    with caplog.at_level(logging.DEBUG, logger="scarecrow.live_summary_requests"):
        thread = threading.Thread(target=run)
        thread.start()
        try:
            assert started.wait(2), "Pass A did not reach the blocked fake child"
            deadline = time.monotonic() + 2
            while not child.prompts and time.monotonic() < deadline:
                time.sleep(0.001)
            assert child.prompts, "fake child did not receive the Pass-A request"
            mutate(scheduler)
        finally:
            child.gate.set()
            thread.join(3)
    assert not thread.is_alive(), "Pass A worker did not finish"
    assert not errors
    assert len(result) == 1
    return result[0]


def _open_set_scheduler(tmp_path, child):
    scheduler, *_ = bound(tmp_path, child)
    scheduler._entries = [(SELECTED_ENTRY_ID, "sys"), ("other", "sys")]
    scheduler._pending_lines = [
        _Line(SELECTED_ENTRY_ID, "sys", "Synthetic selected line", 1.0)
    ]
    scheduler._speaker_ops = [
        _detect(SELECTED_ENTRY_ID, "ls:1", name="Initial speaker")
    ]
    return scheduler


def test_unrelated_placeholder_churn_does_not_fence_blocked_pass_a(tmp_path, caplog):
    child = FakeChild(
        [json.dumps(batch("Selected content covered"))], threading.Event()
    )
    scheduler, *_ = bound(tmp_path, child)
    scheduler._entries = [(SELECTED_ENTRY_ID, "sys"), ("other", "sys")]
    scheduler._pending_lines = [
        _Line(SELECTED_ENTRY_ID, "sys", "Synthetic selected line", 1.0)
    ]
    scheduler._speaker_ops = [roster_op_from_names([("Member", "sys")], [])]

    def add_unrelated_placeholder(current):
        with current._lock:
            current._speaker_ops.append(
                _detect(
                    "other",
                    "ls:voice:sys:1",
                    cluster="c:sys:2",
                )
            )

    assert _run_blocked_pass(scheduler, child, add_unrelated_placeholder, caplog)
    assert scheduler._stored_state["overview"] == "Selected content covered"
    assert scheduler._pending_lines == []
    assert "ls:voice:sys:1" not in child.prompts[0][1]
    assert "Speaker 1" not in child.prompts[0][1]
    assert "reason=" not in caplog.text
    assert SELECTED_ENTRY_ID not in caplog.text


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("line", "selected_lines"),
        ("speaker", "selected_speakers"),
        ("name", "selected_names"),
        ("context", "context"),
        ("generation", "generation"),
    ],
)
def test_selected_changes_fence_answer_and_later_pass_covers_current_input(
    tmp_path, caplog, mutation, reason
):
    child = FakeChild(
        [
            json.dumps(batch("Obsolete synthetic answer")),
            json.dumps(batch("Current synthetic answer")),
        ],
        threading.Event(),
    )
    scheduler = _open_set_scheduler(tmp_path, child)
    if mutation == "context":
        scheduler._annotation_events = [note_event("Initial context", "ctx", "CONTEXT")]

    def change_selected_input(current):
        with current._lock:
            if mutation == "line":
                current._pending_lines = [
                    _Line(SELECTED_ENTRY_ID, "sys", "Edited synthetic line", 1.0)
                ]
            elif mutation == "speaker":
                current._speaker_ops.append(
                    _detect(SELECTED_ENTRY_ID, "ls:2", name="Second speaker")
                )
            elif mutation == "name":
                current._speaker_ops.append(_label("ls:1", "Renamed speaker"))
            elif mutation == "context":
                current._annotation_events[0]["text"] = "Updated synthetic context"
            elif mutation == "generation":
                current._generation += 1

    assert not _run_blocked_pass(scheduler, child, change_selected_input, caplog)
    assert scheduler._stored_state is None
    assert len(scheduler._pending_lines) == 1
    assert f"reason={reason}" in caplog.text
    assert SELECTED_ENTRY_ID not in caplog.text
    assert "Synthetic" not in caplog.text

    assert scheduler._run_pass_a(
        scheduler._generation, scheduler._stored_state, list(scheduler._pending_lines)
    )
    assert scheduler._stored_state["overview"] == "Current synthetic answer"
    assert scheduler._pending_lines == []
