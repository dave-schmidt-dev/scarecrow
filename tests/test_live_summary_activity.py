"""Synthetic transition, fencing and content-preservation regression tests."""

from __future__ import annotations

import json
import signal
import threading
from types import SimpleNamespace

import pytest

from scarecrow.live_summary import LiveSummaryScheduler
from scarecrow.live_summary_child import completion_metadata
from scarecrow.live_summary_sections import (
    PASS_A_SYSTEM,
    append_new_items,
    clean_item_prefix,
    stamp_sections,
)
from scarecrow.native_runtime.live_summary_handler import handle_live_summary_snapshot
from tests.test_live_summary import (
    FakeChild,
    FakeTranscriber,
    batch,
    sections,
)
from tests.test_live_summary_append import FakeClock


def bound(tmp_path, child=None):
    """Bind a synthetic session without a background transcript polling thread."""
    clock = FakeClock()
    transcriber = FakeTranscriber()
    signals = []
    child = child or FakeChild([json.dumps(batch("Material decision."))])
    scheduler = LiveSummaryScheduler(
        gguf_path="synthetic.gguf",
        clock=clock,
        transcriber=transcriber,
        spawn_fn=lambda _: child,
        signal_fn=lambda pid, sig: signals.append((pid, sig)),
    )
    events = []
    scheduler._session_dir = tmp_path
    scheduler._emit_callback = events.append
    return scheduler, clock, transcriber, signals, events


def test_transitions_preserve_content_revision_recency_and_notes(tmp_path):
    scheduler, clock, _, _, events = bound(tmp_path)
    content = sections("Keep prior notes.")
    scheduler._stored_state = content
    scheduler._publish(content, content, "annotations_unavailable")
    original = events[-1]
    scheduler._set_activity("preparing", reason="speaker_changes")
    clock.advance(2)
    scheduler._set_activity("inference")
    clock.advance(3)
    scheduler._set_activity("yielding")
    assert events[-1]["activity"]["elapsed_seconds"] == 5
    clock.advance(100)
    scheduler._set_activity("inference")
    assert events[-1]["activity"]["elapsed_seconds"] == 5
    for event in events:
        assert event["revision"] == original["revision"]
        assert event["updated_at"] == original["updated_at"]
        if event is original:
            assert event["sections"] == original["sections"]
        else:
            assert event["activity_only"] is True
            assert "sections" not in event
            assert "stored_state" not in event and "seed_sections" not in event
        assert event["status"] == "annotations_unavailable"
    scheduler._set_activity(None)
    assert events[-1]["activity"] is None
    document = json.loads((tmp_path / "live_summary.json").read_text())
    assert document["stored_state"] == content
    assert document["updated_at"] == original["updated_at"]


def test_first_activity_is_visible_without_creating_content(tmp_path):
    scheduler, _, _, _, events = bound(tmp_path)
    scheduler._set_activity("preparing", reason="new_conversation")
    assert events[-1]["revision"] == 0
    assert events[-1]["updated_at"] == 0
    assert events[-1]["activity_only"] is True
    assert "sections" not in events[-1]
    assert not (tmp_path / "live_summary.json").exists()
    assert events[-1]["activity"]["phase"] == "preparing"


def test_snapshot_restores_current_activity_without_new_revision(tmp_path):
    scheduler, _, _, _, events = bound(tmp_path)
    scheduler._set_activity("yielding", reason="updated_notes_tasks")
    received = []
    coordinator = SimpleNamespace(
        _capture_session_id=lambda: str(tmp_path),
        _emit=lambda name, **payload: received.append(payload),
        capture=SimpleNamespace(live_summary_scheduler=scheduler),
    )
    assert handle_live_summary_snapshot(coordinator, {}) == {"ok": True, "revision": 0}
    assert received[0]["activity"] == events[-1]["activity"]
    assert received[0]["activity_only"] is True
    assert "sections" not in received[0]


def test_admission_banks_only_active_time_and_abandonment_clears(tmp_path):
    scheduler, clock, transcriber, signals, events = bound(tmp_path)
    child = FakeChild()
    scheduler._child = child
    scheduler._in_flight = True
    scheduler._set_activity("inference")
    clock.advance(4)
    transcriber.pending = 1
    scheduler._poll_admission()
    assert signals[-1] == (child.pid, signal.SIGSTOP)
    assert events[-1]["activity"]["phase"] == "yielding"
    assert events[-1]["activity"]["elapsed_seconds"] == 4
    clock.advance(10)
    transcriber.pending = 0
    scheduler._poll_admission()
    assert signals[-1] == (child.pid, signal.SIGCONT)
    assert events[-1]["activity"]["elapsed_seconds"] == 4
    clock.advance(2)
    transcriber.pending = 1
    scheduler._poll_admission()
    assert events[-1]["activity"]["elapsed_seconds"] == 6
    clock.advance(61)
    scheduler._poll_admission()
    assert scheduler.abandoned == 1
    assert events[-1]["activity"] is None
    assert events[-1]["revision"] == 0
    assert child.closed


@pytest.mark.parametrize("response", ["broken", TimeoutError("synthetic timeout")])
def test_failure_clears_activity_and_retains_prior_notes(tmp_path, response):
    child = FakeChild([response])
    scheduler, _, _, _, events = bound(tmp_path, child)
    prior = sections("Durable notes")
    scheduler._stored_state = prior
    scheduler._publish(prior, prior, "ok")
    scheduler._all_lines = scheduler._pending_lines = [
        SimpleNamespace(entry_id="line_1", source="mic", text="New fact", elapsed=1)
    ]
    scheduler._entries = [("line_1", "mic")]
    scheduler._in_flight = True
    scheduler._set_activity("preparing")
    scheduler._execute_refresh(scheduler._generation)
    assert events[-1]["activity"] is None
    assert events[-1]["status"] == "invalid_output"
    assert (
        next(event for event in reversed(events) if "sections" in event)["sections"][
            "overview"
        ]
        == "Durable notes"
    )
    assert not scheduler._in_flight


def test_stale_completion_cannot_clear_or_replace_new_session_activity(tmp_path):
    gate = threading.Event()
    entered = threading.Event()

    class LateChild(FakeChild):
        def generate(self, *args, **kwargs):
            entered.set()
            assert gate.wait(5)
            return json.dumps(batch("OLD SESSION"))

        def close(self):
            self.closed = True

    scheduler, _, _, _, events = bound(tmp_path, LateChild())
    old_generation = scheduler._generation
    scheduler._pending_lines = [
        SimpleNamespace(entry_id="old", source="mic", text="old", elapsed=1)
    ]
    scheduler._entries = [("old", "mic")]
    worker = threading.Thread(target=scheduler._execute_refresh, args=(old_generation,))
    worker.start()
    assert entered.wait(2)
    with scheduler._lock:
        scheduler._generation += 1
        scheduler._stored_state = None
        scheduler._set_activity("preparing", reason="speaker_changes")
    newest = events[-1]
    gate.set()
    worker.join(2)
    assert not worker.is_alive()
    assert events[-1] == newest
    assert scheduler._stored_state is None
    assert scheduler._activity["reason"] == "speaker_changes"


def test_end_clears_activity_without_discarding_persisted_content(tmp_path):
    scheduler, _, _, _, events = bound(tmp_path)
    prior = sections("Retain notes")
    scheduler._stored_state = prior
    scheduler._publish(prior, prior, "ok")
    scheduler._set_activity("inference")
    scheduler.end()
    assert events[-1]["activity"] is None
    assert json.loads((tmp_path / "live_summary.json").read_text())["sections"] == prior
    old_count = len(events)
    scheduler.end()
    assert len(events) == old_count


def test_activity_timers_are_finite_and_bounded(tmp_path):
    scheduler, clock, _, _, events = bound(tmp_path)
    scheduler._set_activity("preparing")
    clock.now = float("nan")
    scheduler._set_activity("inference")
    assert events[-1]["activity"]["elapsed_seconds"] == 0
    clock.now = 1e20
    scheduler._set_activity("yielding")
    assert events[-1]["activity"]["elapsed_seconds"] == 359999


def test_repeated_prefixes_are_cleaned_without_changing_internal_text():
    raw = "- [1:15] - [1:21] [S:ls:1] commit 2 items [phase 3] by [2:30]."
    assert clean_item_prefix(raw) == (
        75,
        "[S:ls:1] commit 2 items [phase 3] by [2:30].",
    )
    new = batch("")
    new["action_items"] = [raw]
    state, _ = append_new_items(None, new, 17)
    assert state["action_items"] == [
        {"text": "[S:ls:1] commit 2 items [phase 3] by [2:30].", "t": 17}
    ]
    rewrite = sections("")
    rewrite["action_items"] = [raw, "• Missing timestamp [interior]"]
    stamped = stamp_sections(rewrite, None, 99)
    assert stamped["action_items"][0]["t"] == 75
    assert stamped["action_items"][1] == {
        "text": "Missing timestamp [interior]",
        "t": 99,
    }
    assert "without Markdown bullets or timestamp prefixes" in PASS_A_SYSTEM
    assert "All-empty" in PASS_A_SYSTEM


def test_completion_metadata_is_allowlisted_and_invalid_parse_logs_no_content(
    tmp_path, caplog
):
    metadata = completion_metadata(
        {
            "choices": [
                {"finish_reason": "length", "message": {"content": "PRIVATE TEXT"}}
            ],
            "usage": {
                "prompt_tokens": 33,
                "completion_tokens": 2048,
                "secret": "PRIVATE TEXT",
            },
        }
    )
    assert metadata == {
        "finish_reason": "length",
        "prompt_tokens": 33,
        "completion_tokens": 2048,
    }
    scheduler, _, _, _, _ = bound(tmp_path)
    scheduler._log_invalid_output(
        "A",
        '{"PRIVATE TEXT":',
        SimpleNamespace(last_completion_metadata=metadata),
        append=True,
    )
    assert "PRIVATE TEXT" not in caplog.text
    assert "missing_json_object" in caplog.text
    assert "length" in caplog.text


def test_waiting_on_transcription_emits_one_transition_not_poll_updates(tmp_path):
    scheduler, _, transcriber, _, events = bound(tmp_path)
    scheduler._pending_lines = [
        SimpleNamespace(entry_id="a", text="new", source="mic", elapsed=0)
    ]
    scheduler._pending_words = 100
    transcriber.pending = 1
    for _ in range(20):
        scheduler._maybe_start_refresh()
    assert len(events) == 1
    assert events[0]["activity"]["phase"] == "yielding"
    assert not scheduler._in_flight
    scheduler.end()


def test_annotation_arriving_during_pass_b_remains_pending(tmp_path):
    from tests.test_live_summary import note_event

    scheduler, _, _, _, events = bound(tmp_path)
    scheduler._stored_state = sections("Transcript notes")
    original_note = note_event("First note", "a")
    next_note = note_event("New commitment", "b")
    scheduler._annotation_events = [original_note]

    class AppendDuringGeneration(FakeChild):
        def generate(self, *args, **kwargs):
            scheduler._annotation_events.append(next_note)
            scheduler._annotation_dirty = True
            return json.dumps(sections("With original note"))

    scheduler._child = AppendDuringGeneration()
    scheduler._update_display(scheduler._generation)
    assert scheduler._annotation_dirty
    assert events[-1]["sections"]["overview"] == "Transcript notes With original note"


def test_activity_transitions_never_write_or_rebuild_history(tmp_path, monkeypatch):
    import scarecrow.live_summary_publication as module

    scheduler, _, _, _, events = bound(tmp_path)
    content = sections("Durable notes")
    content["key_points"] = [{"text": f"Point {i}", "t": i} for i in range(3000)]
    scheduler._publish(content, content, "ok")
    original = {
        name: (tmp_path / name).read_bytes()
        for name in ("live_summary.json", "live_summary_seed.json")
    }

    def forbidden(*args, **kwargs):
        raise AssertionError("activity must not write or rebuild content")

    monkeypatch.setattr(module, "atomic_write_bytes", forbidden)
    monkeypatch.setattr(scheduler, "_name_index", forbidden)
    for phase in ("preparing", "inference", "yielding", None):
        scheduler._set_activity(phase)
        payload = events[-1]
        assert payload["activity_only"] is True
        assert "sections" not in payload and "summary_chunk" not in payload
        assert len(json.dumps(payload).encode()) < 8192
    assert original == {name: (tmp_path / name).read_bytes() for name in original}


def test_reconnect_overlays_exact_current_activity_on_persisted_content(tmp_path):
    scheduler, _, _, _, _ = bound(tmp_path)
    scheduler._publish(sections("Durable"), None, "ok")
    scheduler._set_activity("inference", reason="updated_notes_tasks")
    received = []
    coordinator = SimpleNamespace(
        _capture_session_id=lambda: str(tmp_path),
        capture=SimpleNamespace(live_summary_scheduler=scheduler),
        _emit=lambda name, **payload: received.append(payload),
    )
    handle_live_summary_snapshot(coordinator, {})
    assert received[0]["sections"]["overview"] == "Durable"
    assert received[-1]["activity_only"] is True
    assert received[-1]["activity"]["phase"] == "inference"
    assert received[-1]["revision"] == received[0]["revision"]
    assert received[-1]["updated_at"] == received[0]["updated_at"]
    scheduler._revision += 1
    received.clear()
    handle_live_summary_snapshot(coordinator, {})
    assert len(received) == 1
    assert "sections" in received[0]


def test_completion_end_restart_reconnect_cannot_restore_stale_inference(tmp_path):
    scheduler, _, _, _, events = bound(tmp_path)
    scheduler._set_activity("inference", reason="new_conversation")
    scheduler._publish(sections("Completed"), None, "ok")
    content = events[-1]
    assert content["activity"]["phase"] == "inference"
    assert json.loads((tmp_path / "live_summary.json").read_text())["activity"] is None
    scheduler.end()
    received = []
    coordinator = SimpleNamespace(
        _capture_session_id=lambda: str(tmp_path),
        capture=SimpleNamespace(live_summary_scheduler=scheduler),
        _emit=lambda name, **payload: received.append(payload),
    )
    handle_live_summary_snapshot(coordinator, {})
    assert len(received) == 1
    assert received[0]["sections"]["overview"] == "Completed"
    assert received[0]["activity"] is None
    coordinator.capture.live_summary_scheduler = None
    received.clear()
    handle_live_summary_snapshot(coordinator, {})
    assert len(received) == 1 and received[0]["activity"] is None
