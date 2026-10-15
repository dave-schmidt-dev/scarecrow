"""A real noncooperative child must exit before capture can open any audio."""

import signal
import time

from scarecrow.live_summary_child import SpawnedChild
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from tests.test_archive_component_jobs import Child, admit, fixture


def noncooperative(conn, _path):
    """Ignore SIGTERM and never read the request; exit on our own after 8s."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    conn.send(("ready",))
    time.sleep(8)


def test_start_reaps_real_noncooperative_child_before_audio_open(tmp_path):
    runtime, capture, session = fixture(tmp_path)
    children = []

    def factory(*_):
        child = SpawnedChild("synthetic", target=noncooperative)
        children.append(child)
        return child

    runtime._archive_model_child_factory = factory
    try:
        admit(runtime, session)
        runtime.start_archive_job("fixture")
        deadline = time.monotonic() + 3
        while not children and time.monotonic() < deadline:
            time.sleep(0.01)
        assert children
        child = children[0]
        deadline = time.monotonic() + 3
        while not child._ready and time.monotonic() < deadline:
            time.sleep(0.01)
        assert child._ready
        started = time.monotonic()
        handle = runtime.dispatch_operation(
            RuntimeCommand(CommandName.START, "start", {})
        )
        # The caller and event reader are free while the lifecycle worker drains.
        runtime.drain_events()
        outcome = handle.wait(6)
        assert outcome.result.ok, outcome.result.error
        assert time.monotonic() - started < 5.2
        assert child._proc.exitcode is not None
        assert not child._proc.is_alive()
        assert capture.opened.is_set()
    finally:
        for child in children:
            child.terminate_and_reap(1)
        runtime.shutdown()


def test_missing_child_reap_ack_fails_before_audio_open(tmp_path):
    runtime, capture, _session = fixture(tmp_path)

    class UnprovenChild(Child):
        def terminate_and_reap(self, timeout):
            return False

    child = UnprovenChild()
    runtime._archive_model_child = child
    try:
        response = runtime.dispatch(RuntimeCommand(CommandName.START, "start", {}))
        assert not response.ok
        assert response.error_code.value == "busy"
        assert not capture.opened.is_set()
    finally:
        runtime._archive_model_child = None
        runtime.shutdown()


def test_start_cancels_pending_automatic_title(tmp_path):
    runtime, _capture, session = fixture(tmp_path)
    try:
        runtime.admit_archive_job(
            recording_id=session.name,
            expected_revision=0,
            intent_id="autotitle",
            kind="title",
            system="Produce a title",
            template={},
        )
        response = runtime.dispatch(RuntimeCommand(CommandName.START, "start", {}))
        assert response.ok
        assert runtime.archive_job_status("autotitle")["state"] == "cancelled"
    finally:
        runtime.shutdown()


def test_start_preserves_metadata_busy_slot_without_blocking_capture(tmp_path):
    runtime, capture, _session = fixture(tmp_path)
    runtime._component_settings_busy = True
    try:
        response = runtime.dispatch(RuntimeCommand(CommandName.START, "start", {}))
        assert response.ok
        assert runtime._component_settings_busy
        assert capture.opened.is_set()
    finally:
        runtime._component_settings_busy = False
        runtime.shutdown()
