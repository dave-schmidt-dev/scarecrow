"""Bounded wire commands, stale bindings and durable accept/reject/Undo replay."""

from __future__ import annotations

import json

import pytest

from scarecrow.enrichment.persistence import RuntimeEnrichmentStore
from scarecrow.enrichment.settings import EnrichmentSettings
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeCommand, RuntimeState
from tests._native_runtime_support import command
from tests.test_enrichment_reconciliation import _edit
from tests.test_enrichment_runtime import (
    ManualExecutor,
    catalog,
    loaded,
    make_live,
    release,
)


def _call(runtime, action="snapshot", **payload):
    return runtime.dispatch(
        RuntimeCommand(
            CommandName.RECORDING_ENRICHMENT,
            "wire-request",
            {"action": action, "recording_id": "session-a", **payload},
        )
    )


def _bindings(snapshot):
    return {
        "expected_" + key: snapshot[key]
        for key in (
            "revision",
            "transcript_revision",
            "transcript_digest",
            "projection_digest",
        )
    }


def _ready(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    assert runtime.dispatch(command("stop", "stop-test")).ok
    release(runtime, capture)
    executor.run()
    return runtime, capture, executor


def test_capability_and_paged_snapshot_have_typed_source_fields(tmp_path):
    runtime, _capture, _executor = _ready(tmp_path)
    capabilities = runtime.dispatch(
        RuntimeCommand(
            CommandName.RECORDING_ENRICHMENT, "caps", {"action": "capabilities"}
        )
    )
    assert capabilities.ok
    assert capabilities.payload["capabilities"]["catalog_references"]
    response = _call(runtime)
    assert response.ok, response.error
    p = response.payload
    assert p["complete"] and p["status"] == "valid"
    assert p["recording_id"] == "session-a"
    row = p["items"][0]
    assert row["span"]["entry_id"] == row["source_id"] == "line_1"
    assert row["mapping_status"] == "exact" and row["catalog_available"]
    assert not row["exportable"]  # proposed references are not accepted evidence
    assert len(json.dumps(p).encode()) <= 128 * 1024
    assert runtime.state is RuntimeState.STOPPED
    runtime.shutdown()


def test_accept_reject_undo_replay_and_aba_guards(tmp_path):
    runtime, _capture, _executor = _ready(tmp_path)
    first = _call(runtime).payload
    item = first["items"][0]
    args = {
        **_bindings(first),
        "reference_id": item["reference_id"],
        "expected_decision_revision": 0,
        "command_id": "decision-1",
    }
    accepted = _call(runtime, "accept", **args)
    assert accepted.ok, accepted.error
    assert accepted.payload["items"][0]["state"] == "accepted"
    replay = _call(runtime, "accept", **args)
    assert replay.ok and replay.payload == accepted.payload
    conflict = _call(runtime, "reject", **args)
    assert not conflict.ok and conflict.error_code.value == "stale"
    undo = _call(
        runtime,
        "undo",
        **_bindings(accepted.payload),
        reference_id=item["reference_id"],
        expected_decision_revision=1,
        command_id="undo-1",
    )
    assert undo.ok and undo.payload["items"][0]["state"] == "proposed"
    stale = _call(
        runtime,
        "accept",
        **_bindings(undo.payload),
        reference_id=item["reference_id"],
        expected_decision_revision=0,
        command_id="decision-aba",
    )
    assert not stale.ok
    rejected = _call(
        runtime,
        "reject",
        **_bindings(undo.payload),
        reference_id=item["reference_id"],
        expected_decision_revision=2,
        command_id="reject-2",
    )
    assert rejected.ok and rejected.payload["items"][0]["state"] == "rejected"
    assert not rejected.payload["items"][0]["exportable"]
    runtime.shutdown()


def test_document_edit_marks_snapshot_stale_and_refuses_decision_until_rebind(tmp_path):
    runtime, _capture, executor = _ready(tmp_path)
    initial = _call(runtime).payload
    _edit(runtime, "line_1", text="Meet Acme now", deleted=True)
    stale = _call(runtime).payload
    assert stale["status"] == "stale" and not stale["complete"]
    assert stale["items"][0]["mapping_status"] == "detached"
    response = _call(
        runtime,
        "accept",
        **_bindings(initial),
        reference_id=initial["items"][0]["reference_id"],
        expected_decision_revision=0,
        command_id="late-accept",
    )
    # A transcript edit since the client's read has its own code, so the Mac
    # client can reread instead of showing the refusal text.
    assert not response.ok and response.error_code.value == "transcript_changed"
    queued = _call(runtime, "reconcile", **_bindings(stale), command_id="reconcile-1")
    assert queued.ok, queued.error
    executor.run()
    current = _call(runtime).payload
    assert current["status"] == "valid" and current["complete"]
    assert current["items"][0]["mapping_status"] == "detached"
    runtime.shutdown()


def test_restart_reads_old_metadata_and_reports_removed_catalog_entry(tmp_path):
    runtime, _capture, _executor = _ready(tmp_path)
    original = _call(runtime).payload
    root = runtime.document_store.recordings_root
    runtime.shutdown()
    fresh = RuntimeCoordinator(
        recordings_root=root,
        enrichment_settings=EnrichmentSettings(),
        enrichment_catalog=type(catalog())("catalog-1", 2, ()),
        enrichment_executor=ManualExecutor(),
    )
    p = _call(fresh).payload
    assert p["items"][0]["url"] == original["items"][0]["url"]
    assert not p["items"][0]["catalog_available"]
    assert p["items"][0]["warning"] == "catalog entry unavailable"
    assert (
        RuntimeEnrichmentStore(root, "session-a", "session-a").frozen_catalog()
        == catalog()
    )
    fresh.shutdown()


@pytest.mark.parametrize(
    "payload",
    [
        {"action": "unknown"},
        {"action": []},
        {"action": "snapshot", "limit": 21},
        {"action": "snapshot", "cursor": True},
        {"action": "snapshot", "bogus": 1},
        {"action": "accept", "reference_id": "ref-1"},
    ],
)
def test_invalid_commands_are_typed_without_capture_state_changes(tmp_path, payload):
    runtime, capture, _executor = _ready(tmp_path)
    before = (capture.session.session_dir / "enrichment.json").read_bytes()
    response = runtime.dispatch(
        RuntimeCommand(
            CommandName.RECORDING_ENRICHMENT,
            "bad-command",
            {"recording_id": "session-a", **payload},
        )
    )
    assert not response.ok
    assert response.error_code.value == "invalid_command"
    assert runtime.state is RuntimeState.STOPPED
    assert (capture.session.session_dir / "enrichment.json").read_bytes() == before
    runtime.shutdown()


def test_pagination_refuses_stale_cursor_and_reconcile_replay_is_idempotent(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line(" ".join(["Acme"] * 25))
    executor.run()
    assert runtime.dispatch(command("stop", "stop-pages")).ok
    release(runtime, capture)
    executor.run()
    first = _call(runtime).payload
    assert len(first["items"]) == first["next_cursor"] == 20
    second = _call(runtime, "read", cursor=20, **_bindings(first))
    assert second.ok and len(second.payload["items"]) == 5
    assert second.payload["next_cursor"] is None
    stale = _bindings(first)
    stale["expected_revision"] -= 1
    assert not _call(runtime, "read", cursor=20, **stale).ok
    queued = _call(
        runtime, "reconcile", command_id="repeat-reconcile", **_bindings(first)
    )
    assert queued.ok
    executor.run()
    replay = _call(
        runtime, "reconcile", command_id="repeat-reconcile", **_bindings(first)
    )
    assert replay.ok
    assert not executor.pending
    runtime.shutdown()


def test_large_valid_metadata_remains_readable_within_frame_budget(tmp_path):
    from dataclasses import replace

    snapshot = catalog()
    entry = replace(
        snapshot.entries[0], metadata={f"field-{i}": "v" * 2048 for i in range(32)}
    )
    snapshot = type(snapshot)(snapshot.catalog_id, 1, (entry,))
    runtime, capture, executor = make_live(tmp_path, snapshot=snapshot)
    capture.line()
    executor.run()
    assert runtime.dispatch(command("stop", "stop-metadata")).ok
    release(runtime, capture)
    executor.run()
    response = _call(runtime)
    assert response.ok, response.error
    assert response.payload["items"][0]["metadata"] == dict(entry.metadata)
    from scarecrow.native_bridge.framing import encode_frame

    assert len(encode_frame(response.to_message())) < 256 * 1024
    runtime.shutdown()


def test_off_mode_live_marker_reads_are_empty_and_accept_conflicts(tmp_path):
    runtime, capture, _executor = make_live(tmp_path, enabled=False)
    capture.line()
    assert runtime.enrichment.settings.mode == "off"
    assert runtime.enrichment.job is None
    assert (capture.session.session_dir / ".active").exists()
    for action in ("snapshot", "read"):
        response = _call(runtime, action)
        assert response.ok, response.error
        assert response.payload["items"] == []
        assert response.payload["total"] == 0
    binding = _call(runtime).payload
    conflict = _call(
        runtime,
        "accept",
        **_bindings(binding),
        reference_id="ref-1",
        expected_decision_revision=0,
        command_id="off-live-accept",
    )
    assert not conflict.ok
    assert conflict.error == "recording source is unavailable"
    assert conflict.error_code.value == "stale"
    runtime.shutdown()


def test_live_snapshot_and_decision_are_independent_of_protected_transcript(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    before = capture.session.transcript_path.read_bytes()
    first = _call(runtime)
    assert first.ok, first.error
    assert first.payload["items"][0]["state"] == "proposed"
    accepted = _call(
        runtime,
        "accept",
        **_bindings(first.payload),
        reference_id=first.payload["items"][0]["reference_id"],
        expected_decision_revision=0,
        command_id="live-accept",
    )
    assert accepted.ok, accepted.error
    assert accepted.payload["items"][0]["state"] == "accepted"
    assert capture.session.transcript_path.read_bytes() == before
    assert (capture.session.session_dir / ".active").exists()
    assert runtime.state is RuntimeState.RECORDING
    assert runtime.dispatch(command("stop", "stop-after-live-decision")).ok
    release(runtime, capture)
    executor.run()
    assert loaded(runtime).document.items[0].state == "accepted"
    runtime.shutdown()


def test_reconcile_admission_cannot_replace_a_new_start_job(tmp_path, monkeypatch):
    import threading

    runtime, _capture, executor = _ready(tmp_path)
    binding = _call(runtime).payload
    reached, resume = threading.Event(), threading.Event()
    original = RuntimeEnrichmentStore.frozen_catalog
    calls = 0

    def delay_snapshot(storage):
        nonlocal calls
        if threading.current_thread().name == "reconcile-request":
            calls += 1
            if calls == 2:  # first call validates load; second prepares the new job
                reached.set()
                assert resume.wait(5)
        return original(storage)

    monkeypatch.setattr(RuntimeEnrichmentStore, "frozen_catalog", delay_snapshot)
    outcomes = []
    worker = threading.Thread(
        target=lambda: outcomes.append(
            _call(
                runtime, "reconcile", command_id="old-reconcile", **_bindings(binding)
            )
        ),
        name="reconcile-request",
    )
    worker.start()
    try:
        assert reached.wait(3)
        assert runtime.dispatch(command("start", "new-start", session="session-b")).ok
        current = runtime.enrichment.job
        assert current.recording_id == "session-b"
    finally:
        resume.set()
        worker.join(5)
    assert not worker.is_alive()
    assert len(outcomes) == 1 and not outcomes[0].ok
    assert outcomes[0].error_code.value == "stale"
    assert runtime.enrichment.job is current
    executor.run()
    runtime.shutdown()


def test_resolve_is_noncreating_and_saved_receipt_survives_transcript_change(tmp_path):
    runtime, capture, _executor = _ready(tmp_path)
    root = runtime.document_store.recordings_root
    directory = capture.session.session_dir
    before = {str(p.relative_to(root)) for p in root.rglob("*")}
    resolved = runtime.dispatch(
        RuntimeCommand(
            CommandName.RECORDING_ENRICHMENT,
            "resolve-address",
            {"action": "resolve", "address": "session-a"},
        )
    )
    assert resolved.ok and resolved.payload["recording_id"] == "session-a"
    assert {str(p.relative_to(root)) for p in root.rglob("*")} == before
    snapshot = _call(runtime).payload
    item = snapshot["items"][0]
    accepted = _call(
        runtime,
        "accept",
        **_bindings(snapshot),
        reference_id=item["reference_id"],
        expected_decision_revision=0,
        command_id="lost-reply",
    )
    assert accepted.ok
    receipt = accepted.payload["receipt"]
    _edit(runtime, "line_1", text="Different corrected text", deleted=False)
    retained = (directory / "enrichment.json").read_bytes()
    found = _call(runtime, "receipt", command_id="lost-reply")
    assert found.ok and found.payload["receipt"] == receipt
    assert _call(runtime, "receipt", command_id="never-sent").payload["receipt"] is None
    assert (directory / "enrichment.json").read_bytes() == retained
    runtime.shutdown()
