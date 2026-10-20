"""Synthetic archive admission and the real post-session owner slot."""

import json
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from scarecrow.capture_executor.core import HeadlessCaptureExecutor
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.native_runtime.primitives import NullCaptureOwner
from scarecrow.runtime_protocol import CommandName, RuntimeCommand, RuntimeState
from tests.helpers import wait_until
from tests.test_summary_requests import ExistingOwner, FakeCompletion, synthetic


class Capture(NullCaptureOwner):
    begin_archive_model_job = HeadlessCaptureExecutor.begin_archive_model_job
    drain_archive_model_job = HeadlessCaptureExecutor.drain_archive_model_job
    release_archive_resident_model = (
        HeadlessCaptureExecutor.release_archive_resident_model
    )

    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self._recording = False
        self._post_processing_pending = False
        self._pipeline_thread = None
        self.opened = threading.Event()
        self.live_summary_scheduler = None

    def start(self, payload):
        self.opened.set()
        return {}


class Child:
    def __init__(self, output="Synthetic report", hold=None, cleanup_hold=None):
        self.output = output
        self.hold = hold
        self.cleanup_hold = cleanup_hold
        self.closed = False
        self.entered = threading.Event()
        self.cleanup_entered = threading.Event()
        self.requests = []

    def generate_request(self, request, **kwargs):
        self.requests.append(request)
        return self.generate(request.system, request.prompt, **kwargs)

    def generate(self, *args, **kwargs):
        self.entered.set()
        if self.hold:
            self.hold.wait(3)
        if self.closed:
            raise InterruptedError("cancelled")
        return self.output

    def terminate_and_reap(self, timeout):
        self.closed = True
        self.cleanup_entered.set()
        if self.cleanup_hold:
            self.cleanup_hold.wait(timeout)
        if self.hold:
            self.hold.set()
        return True


def fixture(tmp_path):
    _store, session, job = synthetic(tmp_path)
    receipt = replace(job.selection.receipt, runtime="llama-cpp-python")
    capture = Capture()
    runtime = RuntimeCoordinator(
        capture=capture,
        recordings_root=tmp_path,
        component_processing_owner=ExistingOwner(FakeCompletion()),
    )
    runtime._component_selection = replace(job.selection, receipt=receipt)
    return runtime, capture, session


def admit(runtime, session, intent="fixture", **kwargs):
    kwargs.setdefault("user_initiated", True)
    return runtime.admit_archive_job(
        recording_id=session.name,
        expected_revision=0,
        intent_id=intent,
        kind="report",
        system="Produce the requested report.",
        template={"name": "fixture"},
        **kwargs,
    )


def finished(runtime, intent="fixture"):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        status = runtime.archive_job_status(intent)
        if status["state"] not in {"running", "admitted"}:
            return status
        time.sleep(0.01)
    raise AssertionError("archive owner did not finish")


def test_passive_admission_same_owner_and_durable_replay(tmp_path):
    runtime, capture, session = fixture(tmp_path)
    allocations = []
    runtime._archive_model_child_factory = lambda *a: allocations.append(a) or Child()
    old = (session / "summary.md").read_bytes()
    try:
        assert admit(runtime, session)["state"] == "admitted"
        assert not allocations
        assert not (session / ".active").exists()
        assert runtime.start_archive_job("fixture")["state"] == "running"
        result = finished(runtime)
        assert result["state"] == "completed"
        assert len(allocations) == 1
        assert capture.drain_archive_model_job(time.monotonic() + 3)
        assert capture._pipeline_thread is None
        assert not (session / ".active").exists()
        assert (session / "summary.md").read_bytes() == old
        assert (
            json.loads(Path(result["result_path"]).read_text())["text"]
            == "Synthetic report"
        )
        assert admit(runtime, session)["state"] == "completed"
        runtime.start_archive_job("fixture")
        assert len(allocations) == 1
    finally:
        runtime.shutdown()


def test_archive_worker_drain_quiescence_with_held_cleanup(tmp_path):
    runtime, capture, session = fixture(tmp_path)
    cleanup_release = threading.Event()
    child = Child(cleanup_hold=cleanup_release)
    runtime._archive_model_child_factory = lambda *a: child
    try:
        assert admit(runtime, session)["state"] == "admitted"
        assert runtime.start_archive_job("fixture")["state"] == "running"
        result = finished(runtime)
        assert result["state"] == "completed"
        assert child.cleanup_entered.wait(2)
        assert capture._pipeline_thread is not None
        assert capture._pipeline_thread.is_alive()
        assert not capture.drain_archive_model_job(time.monotonic() + 0.05)
        assert capture._pipeline_thread is not None
        assert capture._pipeline_thread.is_alive()
        cleanup_release.set()
        assert capture.drain_archive_model_job(time.monotonic() + 3)
        assert capture._pipeline_thread is None
    finally:
        cleanup_release.set()
        runtime.shutdown()


@pytest.mark.parametrize(
    "lease", ["capture", "postprocessing", "worker", "state", "settings"]
)
def test_held_lease_defers_before_child_allocation(tmp_path, lease):
    runtime, capture, session = fixture(tmp_path)
    allocations = []
    runtime._archive_model_child_factory = lambda *a: allocations.append(a) or Child()
    held = threading.Event()
    try:
        admit(runtime, session)
        if lease == "capture":
            capture._recording = True
        if lease == "postprocessing":
            capture._post_processing_pending = True
        if lease == "worker":
            capture._pipeline_thread = threading.Thread(target=lambda: held.wait(2))
            capture._pipeline_thread.start()
        if lease == "state":
            runtime._state = RuntimeState.PAUSED
        if lease == "settings":
            runtime._component_settings_busy = True
        assert runtime.start_archive_job("fixture")["state"] == "deferred"
        assert not allocations
        held.set()
        if capture._pipeline_thread:
            capture._pipeline_thread.join(2)
        capture._recording = capture._post_processing_pending = False
        capture._pipeline_thread = None
        runtime._state = RuntimeState.IDLE
        runtime._component_settings_busy = False
        assert runtime.start_archive_job("fixture")["state"] == "running"
        assert finished(runtime)["state"] == "completed"
    finally:
        held.set()
        runtime._state = RuntimeState.IDLE
        runtime.shutdown()


def test_mutation_during_inference_rejects_commit_preserves_old_result(tmp_path):
    runtime, _, session = fixture(tmp_path)
    release = threading.Event()
    child = Child(hold=release)
    runtime._archive_model_child_factory = lambda *a: child
    try:
        admit(runtime, session)
        runtime.start_archive_job("fixture")
        assert child.entered.wait(2)
        with (session / "transcript.jsonl").open("a") as stream:
            stream.write(json.dumps({"type": "note", "text": "changed"}) + "\n")
        release.set()
        assert finished(runtime)["state"] == "failed"
        assert not (session / "archive_jobs/fixture/result.json").exists()
        assert (session / "summary.md").read_text() == "legacy synthetic original"
    finally:
        release.set()
        runtime.shutdown()


@pytest.mark.parametrize("marker", [".active", "phone_import.json"])
def test_active_source_and_implicit_reports_rejected(tmp_path, marker):
    runtime, _, session = fixture(tmp_path)
    try:
        with pytest.raises(ValueError):
            admit(runtime, session, user_initiated=False)
        (session / marker).write_text("{}")
        with pytest.raises(ValueError):
            admit(runtime, session)
        assert not (session / "archive_jobs").exists()
    finally:
        runtime.shutdown()


def test_intent_collision_and_stale_model_rejected(tmp_path):
    runtime, _, session = fixture(tmp_path)
    try:
        admit(runtime, session)
        with pytest.raises(ValueError):
            runtime.admit_archive_job(
                recording_id=session.name,
                expected_revision=0,
                intent_id="fixture",
                kind="title",
                system="Produce title",
                template={},
            )
        runtime._component_selection = replace(runtime._component_selection, revision=2)
        runtime.start_archive_job("fixture")
        assert finished(runtime)["state"] == "failed"
        assert not (session / "archive_jobs/fixture/result.json").exists()
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("ack", [False, True])
def test_resident_child_release_ack_precedes_new_allocation(tmp_path, ack):
    runtime, capture, session = fixture(tmp_path)
    calls = []

    class Resident:
        def terminate_and_reap(self, timeout):
            calls.append("reap")
            return ack

    class Scheduler:
        _lock = threading.RLock()
        _child = Resident()

        def end(self):
            calls.append("release")

    capture.live_summary_scheduler = Scheduler()
    runtime._archive_model_child_factory = lambda *a: (
        calls.append("allocate") or Child()
    )
    try:
        admit(runtime, session)
        runtime.start_archive_job("fixture")
        status = finished(runtime)
        assert status["state"] == ("completed" if ack else "failed")
        assert calls == (
            ["release", "reap", "allocate"] if ack else ["release", "reap"]
        )
    finally:
        capture._archive_resident_child = None
        runtime.shutdown()


def test_timeout_retry_keeps_same_intent_and_input(tmp_path):
    runtime, _, session = fixture(tmp_path)

    class TimeoutChild(Child):
        def generate(self, *args, **kwargs):
            raise TimeoutError("synthetic")

    runtime._archive_model_child_factory = lambda *a: TimeoutChild()
    try:
        before = admit(runtime, session)
        runtime.start_archive_job("fixture")
        assert finished(runtime)["error"] == "archive_timeout"
        # The job reports "failed" before its worker has reaped the child and
        # freed the lane; a retry in that window is deferred by design.
        wait_until(lambda: lane_idle(runtime), message="archive lane not freed")
        runtime._archive_model_child_factory = lambda *a: Child()
        runtime.start_archive_job("fixture")
        after = finished(runtime)
        assert after["state"] == "completed"
        assert after["intent_digest"] == before["intent_digest"]
    finally:
        runtime.shutdown()


def lane_idle(runtime):
    """True once a finished worker has reaped its child and released the lane."""
    with runtime._archive_jobs_lock:
        return (
            runtime._archive_active_intent is None
            and runtime._archive_model_child is None
            and not runtime._component_settings_busy
        )


class _NoReleaseExecutor:
    """Executor stand-in that drops the worker-permit release task."""

    def __init__(self, real):
        self._real = real
        self.dropped = []

    def submit(self, task):
        self.dropped.append(task)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_retry_survives_worker_permit_release_between_read_and_start(tmp_path):
    """The release task may free the job's permit after start read it.

    Before the fix the retry installed that released permit into the job and
    the new worker failed with ``recording permit already released``.
    """
    runtime, _, session = fixture(tmp_path)

    class TimeoutChild(Child):
        def generate(self, *args, **kwargs):
            raise TimeoutError("synthetic")

    executor = _NoReleaseExecutor(runtime._archive_executor)
    runtime._archive_executor = executor
    runtime._archive_model_child_factory = lambda *a: TimeoutChild()
    try:
        admit(runtime, session)
        runtime.start_archive_job("fixture")
        assert finished(runtime)["error"] == "archive_timeout"
        wait_until(lambda: executor.dropped and lane_idle(runtime))
        job = runtime._archive_jobs["fixture"]
        stale = job["permit"]
        first_worker = job["worker"]
        first_worker.join(3)
        original = stale.check_current
        raced = []

        def check_then_race():
            original()
            if not raced:
                raced.append(True)
                # The queued release task runs exactly here: after start read
                # the permit and checked it, before it takes the owner locks.
                runtime._release_archive_worker_permit("fixture", first_worker)

        stale.check_current = check_then_race
        runtime._archive_model_child_factory = lambda *a: Child()
        runtime.start_archive_job("fixture")
        assert raced
        assert job.get("permit") is not stale
        after = finished(runtime)
        assert after["state"] == "completed", after
    finally:
        runtime._archive_executor = executor._real
        runtime.shutdown()


def test_unknown_supported_archive_registers_without_reviving_fenced_address(tmp_path):
    runtime, capture, session = fixture(tmp_path)
    book = capture._address_book = runtime.build_address_book()
    runtime._archive_model_child_factory = lambda *a: Child()
    try:
        assert book.resolve(session.name).recording_id is None
        admit(runtime, session)
        assert book.resolve(session.name).status == "current"
        runtime.start_archive_job("fixture")
        assert finished(runtime)["state"] == "completed"
        book._frozen.add(session.name)
        with pytest.raises(ValueError, match="fenced"):
            admit(runtime, session, intent="fenced")
        assert not (session / "archive_jobs/fenced").exists()
    finally:
        runtime.shutdown()


def test_template_drift_rejects_before_model_allocation(tmp_path):
    runtime, _, session = fixture(tmp_path)
    allocations = []
    runtime._archive_model_child_factory = lambda *a: allocations.append(a) or Child()
    try:
        admit(runtime, session)
        runtime.component_template_snapshot = lambda: "changed"
        runtime.start_archive_job("fixture")
        assert finished(runtime)["state"] == "failed"
        assert not allocations
    finally:
        runtime.shutdown()


def test_bridge_status_and_cancel_do_not_wait_for_inference(tmp_path):
    runtime, _, session = fixture(tmp_path)
    release = threading.Event()
    child = Child(hold=release)
    runtime._archive_model_child_factory = lambda *a: child
    try:
        admit(runtime, session)
        runtime.dispatch(
            RuntimeCommand(
                CommandName.ARCHIVE_JOB_START, "begin", {"intent_id": "fixture"}
            )
        )
        assert child.entered.wait(2)
        start = time.monotonic()
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.ARCHIVE_JOB_STATUS, "status", {"intent_id": "fixture"}
            )
        )
        assert response.payload["state"] == "running"
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.ARCHIVE_JOB_CANCEL, "cancel", {"intent_id": "fixture"}
            )
        )
        assert response.payload["state"] == "cancelled"
        assert time.monotonic() - start < 0.5
        assert finished(runtime)["state"] == "cancelled"
    finally:
        release.set()
        runtime.shutdown()
