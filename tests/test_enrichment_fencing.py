"""Causal cancellation, release ordering, Trash races and bounded deadlines."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from types import SimpleNamespace

from scarecrow.capture_executor.postprocessing import PostprocessingMixin
from scarecrow.enrichment.scheduler import MAX_RECONCILE_SECONDS
from scarecrow.enrichment.store import EnrichmentStore
from scarecrow.session.rename_handoff import RecordingFence
from tests._native_runtime_support import command
from tests.test_enrichment_runtime import loaded, make_live, release


def test_start_proceeds_while_old_worker_is_staging_and_fences_replace(
    tmp_path, monkeypatch
):
    import scarecrow.atomic_io as atomic

    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    directory = capture.session.session_dir
    before = (directory / "enrichment.json").read_bytes()
    capture.line("A second Acme mention")
    staged, resume = threading.Event(), threading.Event()
    original = atomic.full_fsync
    blocked = False

    def slow_staging(fd):
        nonlocal blocked
        if threading.current_thread().name == "enrichment-old" and not blocked:
            blocked = True
            staged.set()
            assert resume.wait(5)
        return original(fd)

    monkeypatch.setattr(atomic, "full_fsync", slow_staging)
    worker = threading.Thread(target=executor.run, name="enrichment-old")
    worker.start()
    try:
        assert staged.wait(3)
        assert runtime.dispatch(command("stop", "stop-old")).ok
        assert runtime.dispatch(command("start", "start-new", session="session-b")).ok
        assert not resume.is_set() and worker.is_alive()
    finally:
        resume.set()
        worker.join(5)
    assert not worker.is_alive()
    assert (directory / "enrichment.json").read_bytes() == before
    assert not list(directory.glob(".*.tmp"))
    runtime.shutdown()


def test_cancellation_immediately_before_publication_leaves_old_bytes(
    tmp_path, monkeypatch
):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    directory = capture.session.session_dir
    before = (directory / "enrichment.json").read_bytes()
    capture.line("Another Acme")
    reached, resume = threading.Event(), threading.Event()
    original = EnrichmentStore._publication

    @contextmanager
    def before_gate(store, fd):
        reached.set()
        assert resume.wait(5)
        with original(store, fd):
            yield

    monkeypatch.setattr(EnrichmentStore, "_publication", before_gate)
    worker = threading.Thread(target=executor.run)
    worker.start()
    try:
        assert reached.wait(3)
        runtime.enrichment.admit_start("new-start", 99)
        assert not resume.is_set() and worker.is_alive()
    finally:
        resume.set()
        worker.join(5)
    assert not worker.is_alive()
    assert (directory / "enrichment.json").read_bytes() == before
    runtime.shutdown()


def test_trash_prepare_fences_already_staged_publication(tmp_path, monkeypatch):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    directory = capture.session.session_dir
    before = (directory / "enrichment.json").read_bytes()
    capture.line("Another Acme")
    fence = RecordingFence(directory.parent)
    original = EnrichmentStore._publication
    frozen = False

    @contextmanager
    def prepare_trash(store, fd):
        nonlocal frozen
        if not frozen:
            with fence.transaction():
                record = fence.read(directory.name)
                record["state"] = "prepared"
                fence.write(record)
            frozen = True
        with original(store, fd):
            yield

    monkeypatch.setattr(EnrichmentStore, "_publication", prepare_trash)
    executor.run()
    assert frozen
    assert (directory / "enrichment.json").read_bytes() == before
    assert runtime.enrichment.job.status == "incomplete"
    # Release the synthetic test-only prepare; no recording was moved.
    with fence.transaction():
        record = fence.read(directory.name)
        record["state"] = "current"
        fence.write(record)
    runtime.shutdown()


def test_reconcile_deadline_preserves_previous_complete_atomic_sidecar(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    before = loaded(runtime).document
    release(runtime, capture)
    current = 0.0

    def advancing_clock():
        nonlocal current
        current += MAX_RECONCILE_SECONDS + 1
        return current

    runtime.enrichment.clock = advancing_clock
    executor.run()
    assert runtime.enrichment.job.status == "incomplete"
    assert loaded(runtime).document == before
    runtime.shutdown()


def test_release_hook_enqueues_only_after_marker_removal(tmp_path, monkeypatch):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    import scarecrow.prior_context.signature as signature
    import scarecrow.recording_voice_assignments as voices

    monkeypatch.setattr(
        voices,
        "publish_live_speakers_after_release",
        lambda *_, selection_proof=None, require_release_proof=False: None,
    )
    monkeypatch.setattr(signature, "write_after_release", lambda *_: None)
    order = []
    service = runtime.enrichment
    original = service.after_release

    def enqueue(address, **options):
        assert not (capture.session.session_dir / ".active").exists()
        order.append("queued")
        original(address, **options)

    monkeypatch.setattr(service, "after_release", enqueue)
    owner = SimpleNamespace(
        _session=capture.session,
        post_processing_pending=True,
        _post_processing_pending=True,
        _lock=threading.Lock(),
        _runtime=runtime,
        _check_terminal_commit=lambda: None,
    )
    PostprocessingMixin.complete_postprocessing(owner)
    assert order == ["queued"]
    assert not owner._post_processing_pending
    executor.run()
    assert loaded(runtime).document.complete
    runtime.shutdown()


def test_failed_marker_release_never_schedules_reconciliation(tmp_path, monkeypatch):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    original_job = runtime.enrichment.job
    owner = SimpleNamespace(
        _session=capture.session,
        post_processing_pending=True,
        _terminal_condition=threading.Condition(),
        _terminal_error=None,
        _post_processing_pending=True,
        _lock=threading.Lock(),
        _runtime=runtime,
        _check_terminal_commit=lambda: None,
        _retain_terminal_failure=lambda _: None,
    )
    monkeypatch.setattr(capture.session, "release_active_marker", lambda: None)
    import pytest

    with pytest.raises(RuntimeError, match="release is unproven"):
        PostprocessingMixin.complete_postprocessing(owner)
    assert not executor.pending
    assert not original_job.released
    assert owner._post_processing_pending
    runtime.shutdown()


def test_changed_transcript_immediately_before_replace_refuses_mutation(
    tmp_path, monkeypatch
):
    from scarecrow.enrichment.persistence import RuntimeEnrichmentStore

    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    directory = capture.session.session_dir
    before = (directory / "enrichment.json").read_bytes()
    capture.line("Another Acme")
    original = RuntimeEnrichmentStore._publication
    changed = False

    @contextmanager
    def source_changed(store, fd):
        nonlocal changed
        if not changed:
            capture.session.force_flush()
            path = capture.session.transcript_path
            path.write_text(
                path.read_text().replace("Meet Acme now", "Other Acme text")
            )
            changed = True
        with original(store, fd):
            yield

    monkeypatch.setattr(RuntimeEnrichmentStore, "_publication", source_changed)
    executor.run()
    assert changed
    assert (directory / "enrichment.json").read_bytes() == before
    assert loaded(runtime).status == "stale"
    runtime.shutdown()
