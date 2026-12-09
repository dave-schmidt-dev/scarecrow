"""Automatic refresh uses the canonical guarded archive owner."""

import time

from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from tests.test_native_summary_regeneration import Child, fixture
from tests.test_recording_voice_assignments import seed


def wait_until(predicate):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("automatic summary refresh did not finish")


def setup(tmp_path):
    runtime, _, _ = fixture(tmp_path)
    store, session, _ = seed(tmp_path)
    runtime.speaker_summary_refresh.debounce = 0.05
    child = Child()
    runtime._archive_model_child_factory = lambda *args, **kwargs: child
    return runtime, store, session, child


def correct(runtime, store, *, mutation="voice-1", name="Dave", revision=None):
    doc = store.load_document("recording")
    return runtime.dispatch(
        RuntimeCommand(
            CommandName.RECORDING_VOICE_ASSIGN,
            mutation,
            payload=dict(
                recording_id="recording",
                run_id="run-A",
                segment_id="1",
                source="sys",
                cluster_label="SPEAKER_00",
                name=name,
                expected_revision=doc.revision if revision is None else revision,
                expected_source_sha256=doc.source_sha256,
                mutation_id=mutation,
            ),
        )
    )


def test_correction_automatically_selects_current_summary(tmp_path):
    runtime, store, session, child = setup(tmp_path)
    raw = (session / "transcript.jsonl").read_bytes()
    try:
        response = correct(runtime, store)
        assert response.ok, response
        wait_until(lambda: not runtime.speaker_summary_refresh.pending)
        assert child.entered.is_set()
        doc = store.load_document("recording")
        snapshot = store.snapshot_for_job("recording", doc.revision).to_dict()
        assert doc.entries[0].speaker == "Dave"
        assert snapshot["selected_summary_version_id"]
        assert not snapshot["selected_summary_stale"]
        assert (session / "transcript.jsonl").read_bytes() == raw
    finally:
        runtime.shutdown()


def test_rapid_corrections_coalesce_and_rejected_edit_does_not_queue(tmp_path):
    runtime, store, _, child = setup(tmp_path)
    runtime.speaker_summary_refresh.debounce = 0.3
    try:
        assert correct(runtime, store).ok
        assert correct(runtime, store, mutation="voice-2", name="David").ok
        assert not correct(runtime, store, mutation="bad", revision=0).ok
        wait_until(lambda: not runtime.speaker_summary_refresh.pending)
        assert child.entered.is_set()
        assert len(runtime._archive_jobs) == 1
        assert store.load_document("recording").entries[0].speaker == "David"
    finally:
        runtime.shutdown()


def test_failure_preserves_correction_and_previous_summary(tmp_path):
    runtime, store, session, child = setup(tmp_path)
    child.failure = RuntimeError("synthetic generation failure")
    previous = (session / "summary.md").read_bytes()
    notices = []
    original = runtime.emit_status
    runtime.emit_status = lambda message, **kw: (
        notices.append(message),
        original(message, **kw),
    )[1]
    try:
        assert correct(runtime, store).ok
        wait_until(lambda: not runtime.speaker_summary_refresh.pending)
        assert store.load_document("recording").entries[0].speaker == "Dave"
        assert (session / "summary.md").read_bytes() == previous
        assert any("Summary refresh failed" in text for text in notices)
    finally:
        runtime.shutdown()


def test_busy_capture_defers_and_shutdown_stops_dispatch(tmp_path):
    runtime, store, _, child = setup(tmp_path)
    runtime._archive_lane_available = lambda: False
    assert correct(runtime, store).ok
    time.sleep(0.2)
    assert not child.entered.is_set()
    runtime.shutdown()
    assert runtime.speaker_summary_refresh.closed
    assert not child.entered.is_set()


def test_duplicate_receipt_does_not_regenerate_twice(tmp_path):
    runtime, store, _, _ = setup(tmp_path)
    try:
        assert correct(runtime, store).ok
        wait_until(lambda: not runtime.speaker_summary_refresh.pending)
        assert correct(runtime, store, revision=0).ok
        time.sleep(0.15)
        assert len(runtime._archive_jobs) == 1
    finally:
        runtime.shutdown()


def test_undo_speaker_correction_queues_latest_revision(tmp_path):
    runtime, store, _, child = setup(tmp_path)
    runtime.speaker_summary_refresh.debounce = 0.3
    try:
        assert correct(runtime, store).ok
        doc = store.load_document("recording")
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_UNDO,
                "undo",
                payload=dict(
                    session_id="recording",
                    mutation_id="undo",
                    expected_revision=doc.revision,
                    expected_source_sha256=doc.source_sha256,
                ),
            )
        )
        assert response.ok, response
        assert runtime.speaker_summary_refresh.pending["recording"][0] == 2
        wait_until(lambda: not runtime.speaker_summary_refresh.pending)
        assert child.entered.is_set()
        assert store.load_document("recording").entries[0].speaker == "base"
    finally:
        runtime.shutdown()


def test_new_correction_cancels_superseded_generation(tmp_path):
    import threading

    runtime, store, _, _ = setup(tmp_path)
    first = Child(hold=threading.Event())
    second = Child()
    children = iter([first, second])
    runtime._archive_model_child_factory = lambda *args, **kwargs: next(children)
    try:
        assert correct(runtime, store).ok
        wait_until(first.entered.is_set)
        assert correct(runtime, store, mutation="second", name="David").ok
        wait_until(lambda: not runtime.speaker_summary_refresh.pending)
        assert first.closed
        assert second.entered.is_set()
        doc = store.load_document("recording")
        assert not store.snapshot_for_job("recording", doc.revision).to_dict()[
            "selected_summary_stale"
        ]
        assert doc.entries[0].speaker == "David"
    finally:
        runtime.shutdown()


def test_read_recovers_persisted_correction_after_restart(tmp_path):
    from tests.test_recording_voice_assignments import assign

    runtime, store, _, child = setup(tmp_path)
    try:
        assign(store)
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ,
                "read",
                payload={"session_id": "recording"},
            )
        )
        assert response.ok, response
        wait_until(lambda: child.entered.is_set())
        wait_until(lambda: not runtime.speaker_summary_refresh.pending)
    finally:
        runtime.shutdown()


def test_read_recovers_speaker_undo_after_restart(tmp_path):
    from scarecrow.native_runtime import RuntimeCoordinator
    from tests.test_native_summary_regeneration import Capture
    from tests.test_recording_voice_assignments import assign
    from tests.test_summary_requests import ExistingOwner, FakeCompletion

    runtime, store, _, _ = setup(tmp_path)
    doc = store.load_document("recording")
    assign(store)
    doc = store.load_document("recording")
    store.undo(
        "recording",
        mutation_id="undo-speaker",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
    )
    runtime.shutdown()

    restarted = RuntimeCoordinator(
        capture=Capture(),
        recordings_root=tmp_path,
        component_processing_owner=ExistingOwner(FakeCompletion()),
    )
    refresh_requests = []
    restarted.speaker_summary_refresh.request = lambda *args: refresh_requests.append(
        args
    )
    try:
        response = restarted.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ,
                "read-after-undo",
                payload={"session_id": "recording", "cursor": 0},
            )
        )
        assert response.ok, response
        assert refresh_requests == [("recording", 2)]
    finally:
        restarted.shutdown()


def test_read_does_not_recover_text_edit_undo_after_restart(tmp_path):
    from scarecrow.native_runtime import RuntimeCoordinator
    from tests.test_native_summary_regeneration import Capture
    from tests.test_summary_requests import ExistingOwner, FakeCompletion

    runtime, store, _, _ = setup(tmp_path)
    doc = store.load_document("recording")
    entry = doc.entries[0]
    store.apply_edits(
        "recording",
        edits=[
            {
                "entry_id": entry.entry_id,
                "expected_digest": entry.source_digest,
                "text": "edited text",
            }
        ],
        mutation_id="text-edit",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
    )
    doc = store.load_document("recording")
    store.undo(
        "recording",
        mutation_id="undo-text",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
    )
    runtime.shutdown()

    restarted = RuntimeCoordinator(
        capture=Capture(),
        recordings_root=tmp_path,
        component_processing_owner=ExistingOwner(FakeCompletion()),
    )
    refresh_requests = []
    restarted.speaker_summary_refresh.request = lambda *args: refresh_requests.append(
        args
    )
    try:
        response = restarted.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ,
                "read-after-text-undo",
                payload={"session_id": "recording", "cursor": 0},
            )
        )
        assert response.ok, response
        assert refresh_requests == []
    finally:
        restarted.shutdown()


def test_proofless_reads_do_not_accumulate_recovery_addresses(tmp_path):
    runtime, store, _session, _child = setup(tmp_path)
    try:
        for index in range(20):
            address = f"proofless-{index}"
            (store.recordings_root / address).mkdir()
            runtime.speaker_summary_refresh.recover_pending_release(address)
        assert runtime.speaker_summary_refresh.release_recovery_inflight == set()
    finally:
        runtime.shutdown()
