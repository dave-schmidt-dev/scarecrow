"""Native-runtime triggers for verified audio compaction of fresh recordings.

One end-to-end test drives the real coordinator, headless capture owner, and
``Session`` exactly like ``test_native_runtime_postprocessing._finish`` with
synthetic audio; the remaining cases patch ``compact_recording`` at the
trigger seam and drive the completion callback through the real coordinator.
"""

from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
import soundfile as sf

from scarecrow.legacy_summary import native_pipeline
from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.native_runtime import audio_compaction_trigger as trigger
from scarecrow.pipeline import PostSessionResult
from scarecrow.recording_document import DocumentCapacityError
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session import Session
from scarecrow.session.audio_compaction import CompactionResult
from scarecrow.session.rename_handoff import AddressBook, RecordingFence
from tests._native_runtime_support import (
    FakeCapture,
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessTranscriber,
    command,
)
from tests.test_audio_compaction import _write_registry

SESSION_NAME = "2026-11-11-10-00-00"


def _synthetic_audio(session_dir: Path, *, frames: int = 300) -> None:
    """Write one small synthetic PCM_16 WAV and its complete registry."""
    rng = np.random.default_rng(frames)
    data = rng.integers(-(2**15), 2**15, size=(frames, 1), dtype=np.int16)
    sf.write(session_dir / "audio.wav", data, 16000, format="WAV", subtype="PCM_16")
    _write_registry(
        session_dir,
        session_dir.name,
        [("audio", frames, 16000, ("ch0",), "mic", "complete")],
    )


def _record_and_finish(root: Path, *, compaction=None):
    """Record, stop, and post-process one real session exactly like ``_finish``."""
    session = Session(base_dir=root, name=SESSION_NAME)
    _synthetic_audio(session.session_dir)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    events: list = []
    runtime = RuntimeCoordinator(
        capture=owner, event_sink=events.append, recordings_root=root
    )
    assert runtime.dispatch(command("start", surface="native")).ok
    assert runtime.dispatch(command("stop", "stop-1")).ok
    assert runtime.state is RuntimeState.PROCESSING
    # Patch the name where the native wrapper looks it up, not its origin.
    with contextlib.ExitStack() as stack:
        pipeline = stack.enter_context(
            patch.object(native_pipeline, "run_post_session_pipeline")
        )
        pipeline.side_effect = lambda _dir, **_kwargs: PostSessionResult()
        if compaction is not None:
            stack.enter_context(patch.object(trigger, "compact_recording", compaction))
        assert runtime.start_pending_postprocessing()
        worker = owner._pipeline_thread
        assert worker is not None
        worker.join(timeout=5.0)
        assert not worker.is_alive()
    finished = [e for e in events if e.name is EventName.PIPELINE_FINISHED]
    assert len(finished) == 1
    return session, runtime, events, finished[0].payload


def _assert_fence_released(root: Path, address: str) -> None:
    """An exclusive fence lease proves every shared permit was released."""
    fence = RecordingFence(root)
    deadline = time.monotonic() + 5.0
    while True:
        try:
            with fence.lease(address, exclusive=True, timeout=0.5):
                return
        except DocumentCapacityError:
            if time.monotonic() >= deadline:
                pytest.fail("the fence permit was not released after the run")


def test_fresh_stop_compacts_the_recording_end_to_end(tmp_path) -> None:
    """A real Start/Stop/post-processing run replaces the WAV with a FLAC."""
    root = tmp_path / "with-compaction"
    root.mkdir()
    session, _runtime, _events, payload = _record_and_finish(root)
    directory = session.session_dir

    assert not (directory / "audio.wav").exists()
    assert (directory / "audio.flac").is_file()
    record = json.loads((directory / "audio_compaction.json").read_text())
    assert record["schema"] == "scarecrow.audio_compaction.v1"
    assert record["assets"]["audio"]["subtype"] == "PCM_16"
    assert sf.info(directory / "audio.flac").frames == 300

    baseline_root = tmp_path / "without-compaction"
    baseline_root.mkdir()
    *_baseline, baseline_payload = _record_and_finish(
        baseline_root, compaction=lambda *_args, **_kwargs: CompactionResult((), {}, {})
    )
    assert payload == baseline_payload

    _assert_fence_released(root, directory.name)


class _SyncPostprocessingCapture(FakeCapture):
    """Fake capture that finishes post-processing on the caller's thread."""

    def __init__(self, session_dir: Path) -> None:
        super().__init__()
        self.session = SimpleNamespace(session_dir=session_dir)
        self.post_processing_pending = True
        self.recovery_warning = None
        self._pipeline_thread = None
        self.completion_flags: dict = {}

    def begin_postprocessing(self, on_complete) -> bool:
        flags = dict(self.completion_flags)
        self.calls.append(("begin_postprocessing", None))
        on_complete(
            flags.pop("success", True),
            flags.pop("error", None),
            recording_address=flags.pop(
                "recording_address", self.session.session_dir.name
            ),
            **flags,
        )
        return True

    def recover_postprocessing(self, session_name=None) -> str:
        self.calls.append(("recover", session_name))
        self.session = SimpleNamespace(session_dir=Path(self.session.session_dir))
        return "resumable"

    def prepare_legacy_reprocessing(self, session_name, _expected_digest) -> None:
        self.calls.append(("prepare_legacy", session_name))
        self.session = SimpleNamespace(session_dir=Path(self.session.session_dir))


def _sync_runtime(tmp_path: Path, name: str = SESSION_NAME):
    """Coordinator whose fake capture completes post-processing in place."""
    directory = tmp_path / name
    directory.mkdir()
    capture = _SyncPostprocessingCapture(directory)
    events: list = []
    runtime = RuntimeCoordinator(
        capture=capture, event_sink=events.append, recordings_root=tmp_path
    )
    return capture, runtime, events


def _stop_cycle(runtime: RuntimeCoordinator) -> None:
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("stop", "stop-1")).ok
    assert runtime.start_pending_postprocessing()


def test_normal_stop_compacts_once_before_pipeline_finished(tmp_path) -> None:
    _capture, runtime, events = _sync_runtime(tmp_path)
    lane: list[tuple] = []

    def sink(event) -> None:
        events.append(event)
        lane.append((event.name.value, event.payload.get("action")))

    runtime.bind_event_sink(sink)

    def record_compaction(_directory, **_kwargs):
        lane.append(("compacted", None))
        return CompactionResult(("audio",), {}, {})

    with patch.object(trigger, "compact_recording", side_effect=record_compaction):
        _stop_cycle(runtime)
    order = [entry[0] for entry in lane]
    assert order.count("compacted") == 1
    assert lane[order.index("compacted") - 1] == ("status", None)
    assert order.index("compacted") < order.index("pipeline_finished")
    assert order.index("pipeline_finished") < lane.index(("lifecycle", "stopped"))
    statuses = [
        e for e in events if e.name is EventName.STATUS and "message" in e.payload
    ]
    assert statuses[-1].payload["message"] == trigger.FINALIZING_STATUS


def test_summary_skipped_run_still_compacts(tmp_path) -> None:
    capture, runtime, events = _sync_runtime(tmp_path)
    capture.completion_flags = {"summary_skipped": True}
    with patch.object(trigger, "compact_recording") as compact:
        _stop_cycle(runtime)
        assert compact.call_count == 1
    finished = [e for e in events if e.name is EventName.PIPELINE_FINISHED]
    assert finished[0].payload["summary_skipped"] is True


@pytest.mark.parametrize(
    "flags",
    [
        {"discarded": True},
        {"processing_skipped": True},
        {"review_timed_out": True},
        {"success": False, "error": "synthetic stage failure"},
        {"recording_address": None},
        {"recording_address": ""},
    ],
)
def test_excluded_completions_never_compact(tmp_path, flags) -> None:
    capture, runtime, _events = _sync_runtime(tmp_path)
    capture.completion_flags = dict(flags)
    with patch.object(trigger, "compact_recording") as compact:
        _stop_cycle(runtime)
        assert compact.call_count == 0


def test_recovered_run_does_not_compact(tmp_path) -> None:
    capture, runtime, events = _sync_runtime(tmp_path)
    with patch.object(trigger, "compact_recording") as compact:
        _stop_cycle(runtime)
        assert compact.call_count == 1
        response = runtime.dispatch(
            command(
                "recover", "recover-1", session_dir=capture.session.session_dir.name
            )
        )
        assert response.ok
        assert compact.call_count == 1
    assert len([e for e in events if e.name is EventName.PIPELINE_FINISHED]) == 2
    assert runtime.state is RuntimeState.STOPPED


def test_legacy_reprocess_run_does_not_compact(tmp_path) -> None:
    capture, runtime, _events = _sync_runtime(tmp_path)
    with patch.object(trigger, "compact_recording") as compact:
        _stop_cycle(runtime)
        assert compact.call_count == 1
        runtime.reprocess_legacy(capture.session.session_dir.name, "0" * 64)
        assert compact.call_count == 1
    assert runtime.state is RuntimeState.STOPPED


@pytest.mark.parametrize("failure", ["raise", "problems"])
def test_failed_compaction_warns_and_leaves_the_result_identical(
    tmp_path, failure
) -> None:
    _capture, runtime, events = _sync_runtime(tmp_path)

    def failing(_directory, **_kwargs):
        if failure == "raise":
            raise RuntimeError("synthetic compaction failure")
        return CompactionResult((), {}, {"audio": "flac verification failed"})

    with patch.object(trigger, "compact_recording", side_effect=failing):
        _stop_cycle(runtime)
    with patch.object(
        trigger, "compact_recording", lambda *_a, **_k: CompactionResult((), {}, {})
    ):
        _stop_cycle(runtime)
    finished = [e for e in events if e.name is EventName.PIPELINE_FINISHED]
    assert len(finished) == 2
    assert finished[0].payload == finished[1].payload
    warning_events = [e for e in events if e.name is EventName.WARNING]
    assert [w.payload["message"] for w in warning_events] == [trigger.KEPT_WARNING]
    assert runtime.state is RuntimeState.STOPPED


def _trigger_runtime(tmp_path: Path, *, book: AddressBook | None):
    """Minimal runtime stand-in exercising the trigger's own seams."""
    store = RecordingDocumentStore(tmp_path)
    capture = SimpleNamespace(_address_book=book)
    statuses: list = []

    def emit_status(message, *, warning=False, **_payload):
        statuses.append((message, warning))

    runtime = SimpleNamespace(
        document_store=store, capture=capture, emit_status=emit_status
    )
    return runtime, store, statuses


def _track_admissions(monkeypatch, book, store) -> list:
    """Record whether each compaction ran under admission or the fence."""
    used: list = []
    real_admission = book.admission if book is not None else None
    real_acquire = store.trash_fence.acquire

    def tracked_admission(address):
        used.append(("admission", address))
        return real_admission(address)

    def tracked_acquire(address, **kwargs):
        used.append(("fence", address))
        return real_acquire(address, **kwargs)

    if book is not None:
        monkeypatch.setattr(book, "admission", tracked_admission)
    monkeypatch.setattr(store.trash_fence, "acquire", tracked_acquire)
    return used


def test_current_resolution_compacts_under_book_admission(
    tmp_path, monkeypatch
) -> None:
    session = tmp_path / SESSION_NAME
    session.mkdir()
    book = AddressBook(tmp_path)
    book.register(SESSION_NAME, SESSION_NAME)
    runtime, store, statuses = _trigger_runtime(tmp_path, book=book)
    used = _track_admissions(monkeypatch, book, store)
    calls: list = []

    def fake_compact(directory, *, check=None, status=None):
        calls.append((directory, check, status))
        return CompactionResult(("audio",), {}, {})

    monkeypatch.setattr(trigger, "compact_recording", fake_compact)
    trigger.compact_finished_recording(runtime, SESSION_NAME)
    assert used == [("admission", SESSION_NAME)]
    assert calls[0][0] == session
    assert callable(calls[0][1]) and calls[0][2] is None
    assert statuses[0] == (trigger.FINALIZING_STATUS, False)


def test_unknown_address_compacts_under_the_trash_fence(tmp_path, monkeypatch) -> None:
    session = tmp_path / SESSION_NAME
    session.mkdir()
    book = AddressBook(tmp_path)  # knows no address
    runtime, store, statuses = _trigger_runtime(tmp_path, book=book)
    used = _track_admissions(monkeypatch, book, store)
    monkeypatch.setattr(
        trigger, "compact_recording", lambda *_a, **_k: CompactionResult((), {}, {})
    )
    trigger.compact_finished_recording(runtime, SESSION_NAME)
    assert used == [("fence", SESSION_NAME)]
    assert statuses[0] == (trigger.FINALIZING_STATUS, False)


def test_absent_book_compacts_under_the_trash_fence(tmp_path, monkeypatch) -> None:
    session = tmp_path / SESSION_NAME
    session.mkdir()
    runtime, store, _statuses = _trigger_runtime(tmp_path, book=None)
    used = _track_admissions(monkeypatch, None, store)
    monkeypatch.setattr(
        trigger, "compact_recording", lambda *_a, **_k: CompactionResult((), {}, {})
    )
    trigger.compact_finished_recording(runtime, SESSION_NAME)
    assert used == [("fence", SESSION_NAME)]


@pytest.mark.parametrize(
    ("journal", "address"),
    [
        (
            {
                "recording_id": "rid-redirect",
                "current": "2026-11-11-16-00-00",
                "redirects": {"2026-11-11-15-00-00": "2026-11-11-16-00-00"},
                "pending": None,
            },
            "2026-11-11-15-00-00",
        ),
        (
            {
                "recording_id": "rid-recovery",
                "current": "2026-11-11-17-00-00",
                "redirects": {},
                "pending": {
                    "old": "2026-11-11-17-00-00",
                    "new": "2026-11-11-18-00-00",
                    "state": "intent",
                },
            },
            "2026-11-11-17-00-00",
        ),
    ],
)
def test_redirect_and_recovery_resolutions_skip_compaction(
    tmp_path, monkeypatch, journal, address
) -> None:
    handoff = tmp_path / ".handoff"
    handoff.mkdir()
    (handoff / f"{journal['recording_id']}.json").write_text(json.dumps(journal))
    book = AddressBook(tmp_path)
    runtime, store, statuses = _trigger_runtime(tmp_path, book=book)
    used = _track_admissions(monkeypatch, book, store)
    monkeypatch.setattr(
        trigger,
        "compact_recording",
        lambda *_a, **_k: pytest.fail("compaction must not run"),
    )
    trigger.compact_finished_recording(runtime, address)
    assert used == []
    assert statuses == []


def test_stale_resolution_skips_compaction(tmp_path, monkeypatch) -> None:
    gone = "2026-11-11-19-00-00"
    book = AddressBook(tmp_path)
    book.register(gone, gone)  # registered identity, absent directory
    runtime, store, statuses = _trigger_runtime(tmp_path, book=book)
    used = _track_admissions(monkeypatch, book, store)
    monkeypatch.setattr(
        trigger,
        "compact_recording",
        lambda *_a, **_k: pytest.fail("compaction must not run"),
    )
    trigger.compact_finished_recording(runtime, gone)
    assert used == []
    assert statuses == []


def test_symlinked_recording_directory_is_never_compacted(
    tmp_path, monkeypatch
) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir()
    (tmp_path / SESSION_NAME).symlink_to(real)
    runtime, _store, statuses = _trigger_runtime(tmp_path, book=None)
    monkeypatch.setattr(
        trigger,
        "compact_recording",
        lambda *_a, **_k: pytest.fail("compaction must not run"),
    )
    trigger.compact_finished_recording(runtime, SESSION_NAME)
    assert statuses == []


class _FakeExecutor:
    """Executor stand-in that records submitted jobs instead of running them."""

    def __init__(self, *, refuse: bool = False) -> None:
        self.jobs: list = []
        self.refuse = refuse

    def submit(self, callback):
        if self.refuse:
            raise RuntimeError("archive executor queue full")
        self.jobs.append(callback)

    def shutdown(self, wait_timeout: float = 0.0) -> None:
        pass


def _unfinished_recording(root: Path, name: str) -> Path:
    directory = root / name
    directory.mkdir()
    (directory / ".audio-compaction").mkdir()
    return directory


def test_resume_job_is_submitted_after_the_lifecycle_event(tmp_path) -> None:
    _capture, runtime, events = _sync_runtime(tmp_path)
    lane: list[tuple] = []
    executor = _FakeExecutor()

    def submit(callback):
        executor.jobs.append(callback)
        lane.append(("resume-submitted", None))

    executor.submit = submit
    runtime._archive_executor = executor

    def sink(event) -> None:
        events.append(event)
        lane.append((event.name.value, event.payload.get("action")))

    runtime.bind_event_sink(sink)

    with patch.object(
        trigger, "compact_recording", lambda *_a, **_k: CompactionResult((), {}, {})
    ):
        _stop_cycle(runtime)
    order = [entry[0] for entry in lane]
    assert ("lifecycle", "stopped") in lane
    stopped = lane.index(("lifecycle", "stopped"))
    assert order.index("pipeline_finished") < stopped
    assert stopped < order.index("resume-submitted")
    assert len(executor.jobs) == 1

    pending = _unfinished_recording(tmp_path, "2026-11-11-20-00-00")
    calls: list = []

    def resumed(directory, *, check=None, status=None):
        calls.append((directory, status))
        return CompactionResult(("audio",), {}, {})

    with patch.object(trigger, "compact_recording", resumed):
        executor.jobs[0]()
    assert calls == [(pending, None)]


def test_resume_job_warns_naming_the_recording_directory(tmp_path) -> None:
    _capture, runtime, events = _sync_runtime(tmp_path)
    executor = _FakeExecutor()
    runtime._archive_executor = executor
    with patch.object(
        trigger, "compact_recording", lambda *_a, **_k: CompactionResult((), {}, {})
    ):
        _stop_cycle(runtime)
    pending = _unfinished_recording(tmp_path, "2026-11-11-21-00-00")

    def problems(_directory, **_kwargs):
        return CompactionResult((), {}, {"audio": "flac verification failed"})

    with patch.object(trigger, "compact_recording", problems):
        executor.jobs[0]()
    warning_events = [e for e in events if e.name is EventName.WARNING]
    assert [w.payload["message"] for w in warning_events] == [
        "Audio compression did not finish for "
        f"{pending.name}; the original audio was kept"
    ]


def test_full_executor_is_ignored_and_the_run_still_finishes(tmp_path) -> None:
    _capture, runtime, events = _sync_runtime(tmp_path)
    runtime._archive_executor = _FakeExecutor(refuse=True)
    with patch.object(trigger, "compact_recording") as compact:
        _stop_cycle(runtime)
        assert compact.call_count == 1
    finished = [e for e in events if e.name is EventName.PIPELINE_FINISHED]
    assert len(finished) == 1
    assert finished[0].payload["success"] is True
    assert runtime.state is RuntimeState.STOPPED


def test_resolution_failure_warns_and_never_raises(tmp_path) -> None:
    """A broken address book must not break the completion callback."""
    (tmp_path / SESSION_NAME).mkdir()

    class _BrokenBook:
        def resolve(self, _address):
            raise OSError("journal unreadable")

    runtime, _store, statuses = _trigger_runtime(tmp_path, book=_BrokenBook())
    trigger.compact_finished_recording(runtime, SESSION_NAME)
    assert statuses == [(trigger.KEPT_WARNING, True)]


def test_admission_that_resolves_non_current_is_skipped(tmp_path, monkeypatch) -> None:
    """A rename landing between resolve and admission compacts nothing."""
    (tmp_path / SESSION_NAME).mkdir()
    book = AddressBook(tmp_path)
    current = SimpleNamespace(
        status="current", recording_id="rec-1", address=SESSION_NAME
    )
    monkeypatch.setattr(book, "resolve", lambda _address: current)
    runtime, _store, statuses = _trigger_runtime(tmp_path, book=book)
    monkeypatch.setattr(
        trigger,
        "compact_recording",
        lambda *_a, **_k: pytest.fail("compaction must not run"),
    )
    trigger.compact_finished_recording(runtime, SESSION_NAME)
    assert statuses == []
