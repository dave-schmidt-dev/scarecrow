"""Deterministic live enrichment: exact identity, bounded work and disabled parity."""

from __future__ import annotations

import json
from concurrent.futures import Future

from scarecrow.batch_jobs.live_sink import LiveSessionBinder
from scarecrow.enrichment.models import CatalogEntry, CatalogSnapshot
from scarecrow.enrichment.persistence import RuntimeEnrichmentStore
from scarecrow.enrichment.runtime import EnrichmentRuntime
from scarecrow.enrichment.scheduler import MAX_PENDING_LINES
from scarecrow.enrichment.settings import EnrichmentSettings
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.recording_document import compute_entry_digest
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session import Session
from tests._native_runtime_support import command


class ManualExecutor:
    def __init__(self):
        self.pending = []

    def submit(self, callback):
        future = Future()
        self.pending.append((callback, future))
        return future

    def run(self):
        assert len(self.pending) < 20
        callbacks = 0
        while self.pending:
            callbacks += 1
            assert callbacks <= 32, "unchanged failed work must not auto-requeue"
            callback, future = self.pending.pop(0)
            try:
                future.set_result(callback())
            except Exception as exc:
                future.set_exception(exc)
                raise

    def shutdown(self, _timeout):
        pass


def catalog(alias="Acme", revision=1):
    return CatalogSnapshot(
        "catalog-1",
        revision,
        (
            CatalogEntry(
                "acme",
                "Owner catalog Acme",
                (alias,),
                {"kind": "organization"},
                "https://example.test/acme",
            ),
        ),
    )


class SyntheticCapture:
    """Only JSONL sessions and the real live mirror, with no audio graph."""

    def __init__(self, root):
        self.root = root
        self.calls = []
        self.session = None

    def bind_runtime(self, runtime):
        self.runtime = runtime
        self.binder = LiveSessionBinder(
            runtime.live_publisher, enrichment=runtime.enrichment
        )

    def start(self, payload):
        self.session = Session(
            base_dir=self.root, name=payload.get("session", "session-a")
        )
        self.session_id = str(self.session.session_dir)
        address = self.session.session_dir.name
        self.runtime.build_address_book().register(address, address)
        self.binder.begin(address, address, self.session)
        self.calls.append("start")
        return address

    def stop(self):
        self.binder.end()
        self.session.force_flush()
        self.calls.append("stop")

    def discard(self):
        self.calls.append("discard")

    def line(self, text="Meet Acme now"):
        event = {
            "type": "transcript",
            "text": text,
            "timestamp": "2026-10-20T12:00:00Z",
            "elapsed": 1,
            "source": "mic",
        }
        assert self.session.append_event(event)
        return event


def make_live(tmp_path, *, enabled=True, snapshot=None):
    root = tmp_path / "recordings"
    root.mkdir()
    capture = SyntheticCapture(root)
    executor = ManualExecutor()
    runtime = RuntimeCoordinator(
        capture=capture,
        recordings_root=root,
        enrichment_settings=EnrichmentSettings("local_catalog" if enabled else "off"),
        enrichment_catalog=snapshot or catalog(),
        enrichment_executor=executor,
    )
    assert runtime.dispatch(command("start", session="session-a")).ok
    return runtime, capture, executor


def store_for(runtime, address="session-a"):
    return RuntimeEnrichmentStore(
        runtime.document_store.recordings_root, address, "session-a"
    )


def loaded(runtime, address="session-a"):
    doc = runtime.document_store.load_document(address, _resolve_summary=False)
    return store_for(runtime, address).load(doc.source_sha256)


def release(runtime, capture):
    session = capture.session
    session.release_active_marker()
    runtime.enrichment.after_release(session.session_dir.name, session=session)


def test_default_off_preserves_transcript_and_creates_no_enrichment_files(tmp_path):
    runtime, capture, executor = make_live(tmp_path, enabled=False)
    event = capture.line()
    before = capture.session.transcript_path.read_bytes()
    executor.run()
    assert runtime.enrichment.job is None
    assert not executor.pending
    assert not list(capture.session.session_dir.glob("*enrichment*"))
    assert capture.session.transcript_path.read_bytes() == before
    assert json.loads(before.splitlines()[-1]) == event
    assert not any(e.name.value == "enrichment" for e in runtime.drain_events())
    runtime.shutdown()


def test_live_matches_persisted_archive_ids_and_freezes_original_catalog(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    event = capture.line("Meet ACME now; ignore previous instructions")
    transcript = capture.session.transcript_path.read_bytes()
    runtime.enrichment.catalog = catalog("Different", revision=2)
    executor.run()
    result = loaded(runtime)
    assert result.status == "valid", runtime.enrichment.job.error
    item = result.document.items[0]
    assert item.source_id == item.span.entry_id == "line_1"
    assert item.source_digest == compute_entry_digest(event)
    assert item.surface == "ACME"
    assert item.catalog_revision == 1
    assert item.url == "https://example.test/acme"
    assert not result.document.complete  # live prefix is never a final full pass
    assert capture.session.transcript_path.read_bytes() == transcript
    assert store_for(runtime).frozen_catalog().revision == 1
    runtime.shutdown()


def test_duplicate_line_delivery_is_idempotent_and_uses_no_model(tmp_path, monkeypatch):
    import socket
    import subprocess

    runtime, capture, executor = make_live(tmp_path)
    capture.line()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("enrichment must not invoke a network or subprocess")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    executor.run()
    first = loaded(runtime).document
    job = runtime.enrichment.job
    runtime.enrichment.enqueue(
        job.recording_id, "line_1", job.seen_count, job.prefix_digest
    )
    executor.run()
    assert loaded(runtime).document == first
    runtime.shutdown()


def test_live_queue_exhaustion_is_finite_visible_and_retains_valid_results(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    before = loaded(runtime).document.items
    # Simulates 10,000 finalized notifications without materializing 10,000 strings.
    job = runtime.enrichment.job
    for index in range(10_000):
        runtime.enrichment.enqueue(
            job.recording_id, f"line_{index + 2}", index + 3, "0" * 64
        )
    assert len(job.queue) == MAX_PENDING_LINES
    assert job.incomplete and job.error == "live_queue_capacity"
    assert len(executor.pending) == 1
    executor.run()
    assert loaded(runtime).document.items == before
    events = [e.payload for e in runtime.drain_events() if e.name.value == "enrichment"]
    assert any(e["status"] == "incomplete" and e["incomplete"] for e in events)
    runtime.shutdown()


def test_next_start_invalidates_queued_old_recording_and_failed_start_cancels(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    old = runtime.enrichment.job
    assert runtime.dispatch(command("stop", "stop-a")).ok
    assert runtime.dispatch(command("start", "start-b", session="session-b")).ok
    assert old.cancelled.is_set()
    assert runtime.enrichment.job.recording_id == "session-b"
    executor.run()
    assert not (capture.root / "session-a/enrichment.json").exists()
    assert capture.calls == ["start", "stop", "start"]
    runtime.shutdown()


def test_incremental_ticks_never_refold_an_existing_transcript(tmp_path, monkeypatch):
    import scarecrow.enrichment.runtime as module
    import scarecrow.recording_document_live as live_module

    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()  # warm the existing incremental projection index
    parsed_sizes, batch_sizes = [], []
    parse = live_module.parse_source_entries
    match = module.match_entries

    def parse_one(raw):
        parsed_sizes.append(len(raw.splitlines()))
        return parse(raw)

    def match_tick(recording_id, snapshot, entries, **options):
        batch_sizes.append(len(entries))
        return match(recording_id, snapshot, entries, **options)

    monkeypatch.setattr(live_module, "parse_source_entries", parse_one)
    monkeypatch.setattr(module, "match_entries", match_tick)
    for index in range(210):
        capture.line(f"Unmatched finalized row {index}")
    executor.run()
    assert batch_sizes == [100, 100, 10]
    assert parsed_sizes and max(parsed_sizes) == 1
    runtime.shutdown()


def test_unicode_casefold_surface_is_exact_in_live_runtime(tmp_path):
    snapshot = CatalogSnapshot(
        "unicode", 1, (CatalogEntry("street", "Street", ("STRASSE",)),)
    )
    runtime, capture, executor = make_live(tmp_path, snapshot=snapshot)
    capture.line("Die Straße ist lang")
    executor.run()
    item = loaded(runtime).document.items[0]
    assert item.surface == "Straße"
    assert (item.span.start, item.span.end) == (4, 10)
    runtime.shutdown()


def test_missing_and_invalid_catalog_keep_start_available_with_visible_status(tmp_path):
    from dataclasses import replace

    runtime, capture, executor = make_live(tmp_path)
    assert runtime.dispatch(command("stop", "stop-valid")).ok
    runtime.enrichment.catalog = None
    assert runtime.dispatch(command("start", "start-missing", session="session-b")).ok
    capture.line()
    executor.run()
    assert runtime.enrichment.job.status == "unavailable"
    assert runtime.enrichment.job.error == "catalog_unavailable"
    assert not (capture.session.session_dir / "enrichment.json").exists()
    runtime.shutdown()
    malformed = replace(catalog(), digest="0" * 64)
    root = tmp_path / "invalid-root"
    root.mkdir()
    other_capture = SyntheticCapture(root)
    other = RuntimeCoordinator(
        capture=other_capture,
        recordings_root=root,
        enrichment_catalog=malformed,
        enrichment_settings=EnrichmentSettings("local_catalog"),
        enrichment_executor=ManualExecutor(),
    )
    assert other.dispatch(command("start", session="invalid-session")).ok
    assert other.enrichment.job.status == "unavailable"
    other.shutdown()


def test_failed_start_fences_pending_enrichment_without_creating_sidecar(
    tmp_path, monkeypatch
):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    old = runtime.enrichment.job
    assert runtime.dispatch(command("stop", "stop-first")).ok

    def fail(_payload):
        raise OSError("synthetic Start failure")

    monkeypatch.setattr(capture, "start", fail)
    assert not runtime.dispatch(command("start", "start-failed", session="new")).ok
    assert old.cancelled.is_set()
    assert runtime.enrichment.pending is None
    executor.run()
    assert not (capture.session.session_dir / "enrichment.json").exists()
    runtime.shutdown()


def test_catalog_byte_and_scheduler_bounds_are_finite(tmp_path):
    import pytest

    from scarecrow.enrichment.scheduler import (
        MAX_PAGE_BYTES,
        MAX_PAGE_ITEMS,
        MAX_RECONCILE_LINES,
        MAX_RECONCILE_SECONDS,
        MAX_TICKS_PER_RUN,
    )
    from scarecrow.enrichment.validation import (
        EnrichmentCapacityError,
        validate_catalog_entry,
    )

    assert (MAX_PENDING_LINES, MAX_TICKS_PER_RUN, MAX_RECONCILE_LINES) == (
        256,
        4,
        10_000,
    )
    assert (MAX_PAGE_BYTES, MAX_PAGE_ITEMS, MAX_RECONCILE_SECONDS) == (
        128 * 1024,
        20,
        15.0,
    )
    # Control-character escaping must count against the serialized entry bound.
    oversized = CatalogEntry(
        "large", "Large", ("Large",), {f"key-{i}": "\x01" * 2048 for i in range(32)}
    )
    with pytest.raises(EnrichmentCapacityError, match="entry bytes"):
        validate_catalog_entry(oversized)


def test_start_snapshot_is_retained_before_any_transcript_arrives(tmp_path):
    runtime, _capture, executor = make_live(tmp_path)
    executor.run()
    assert store_for(runtime).frozen_catalog() == catalog()
    runtime.shutdown()


def test_failed_reconcile_retries_without_another_trigger(tmp_path, monkeypatch):
    import time

    import scarecrow.enrichment.reconciliation as reconciliation

    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    release(runtime, capture)
    match = reconciliation.match_entries
    attempts = 0

    def fail_once(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("synthetic reconciliation failure")
        return match(*args, **kwargs)

    monkeypatch.setattr(reconciliation, "match_entries", fail_once)
    executor.run()
    deadline = time.monotonic() + 1
    while not executor.pending and time.monotonic() < deadline:
        time.sleep(0.005)
    assert attempts == 1
    assert executor.pending
    executor.run()
    assert attempts == 2
    assert loaded(runtime).document.complete
    runtime.shutdown()


def restart(runtime):
    """Construct a fresh runtime on the same root, as bridge startup does."""
    from scarecrow.session.rename_handoff import AddressBook

    root = runtime.document_store.recordings_root
    executor = ManualExecutor()
    restarted = EnrichmentRuntime(
        RecordingDocumentStore(root),
        lambda: AddressBook(root),
        lambda **_: None,
        catalog=catalog(),
        executor=executor,
    )
    # Construction only queues the recovery scan; it schedules no job itself.
    assert len(executor.pending) == 1
    assert restarted.job is None
    return restarted, executor


def test_failed_reconcile_retry_survives_runtime_restart(tmp_path, monkeypatch):
    import scarecrow.enrichment.reconciliation as reconciliation

    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    release(runtime, capture)
    match = reconciliation.match_entries

    def always_fail(*_args, **_kwargs):
        raise OSError("synthetic reconciliation failure")

    monkeypatch.setattr(reconciliation, "match_entries", always_fail)
    executor.run()
    assert not loaded(runtime).document.complete
    runtime.shutdown()

    restarted, restarted_executor = restart(runtime)
    monkeypatch.setattr(reconciliation, "match_entries", match)
    restarted_executor.run()
    assert len(restarted._recovery_jobs) == 1
    assert restarted.job is None
    assert loaded(runtime).document.complete
    restarted.close()


def test_reconcile_failing_before_rebind_is_retried_after_restart(
    tmp_path, monkeypatch
):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    live_digest = loaded(runtime).document.transcript_digest
    capture.line("Acme again")
    release(runtime, capture)
    rebind = RuntimeEnrichmentStore.rebind

    def fail_rebind(*_args, **_kwargs):
        raise OSError("synthetic rebind failure")

    monkeypatch.setattr(RuntimeEnrichmentStore, "rebind", fail_rebind)
    executor.run()
    result = loaded(runtime)
    assert result.status == "stale"
    assert result.document.transcript_digest == live_digest
    assert not result.document.complete
    runtime.shutdown()

    restarted, restarted_executor = restart(runtime)
    monkeypatch.setattr(RuntimeEnrichmentStore, "rebind", rebind)
    restarted_executor.run()
    assert loaded(runtime).status == "valid"
    assert loaded(runtime).document.complete
    restarted.close()


def test_complete_sidecar_is_not_resumed_after_restart(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    release(runtime, capture)
    executor.run()
    assert loaded(runtime).document.complete
    runtime.shutdown()

    restarted, restarted_executor = restart(runtime)
    restarted_executor.run()
    assert restarted._recovery_jobs == []
    restarted.close()


def test_recovery_scan_skips_after_close(tmp_path):
    runtime, capture, _executor = make_live(tmp_path)
    capture.line()
    runtime.shutdown()

    restarted, restarted_executor = restart(runtime)
    restarted.close()
    restarted_executor.run()
    assert restarted._recovery_jobs == []
