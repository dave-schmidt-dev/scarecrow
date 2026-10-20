"""Ordered ``processing_step`` events, their heartbeat, and the native wiring.

Synthetic data only: no capture, audio decoding, models or recordings.
"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.native_runtime.events_state import EventsStateMixin
from scarecrow.pipeline import (
    NativePipelineControlRequestedError,
    run_post_session_pipeline,
)
from scarecrow.processing_steps import (
    HEARTBEAT_THREAD_NAME,
    NOT_NEEDED,
    STOP_REQUESTED,
    SUMMARY_SKIPPED,
    ProcessingSteps,
)
from scarecrow.runtime_protocol import (
    PROCESSING_STEP_ORDER,
    EventName,
    ProcessingStepName,
    ProcessingStepState,
    ProcessingStepUpdate,
    RuntimeEvent,
    RuntimeState,
)

Step = ProcessingStepName
State = ProcessingStepState
RUNNER_STEPS = (
    Step.COMPRESS,
    Step.DIARIZE,
    Step.SPEAKER_REVIEW,
    Step.GENERATE,
    Step.REVIEW,
    Step.PUBLISH,
)
NO_HEARTBEAT = 3600.0
SECRET = "synthetic-secret-detail"


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class Sink:
    """Thread-safe update recorder that lets a test wait for a condition."""

    def __init__(self) -> None:
        self.updates: list[ProcessingStepUpdate] = []
        self._condition = threading.Condition()

    def __call__(self, update: ProcessingStepUpdate) -> None:
        with self._condition:
            self.updates.append(update)
            self._condition.notify_all()

    def wait_for(self, predicate, timeout: float = 5.0) -> None:
        with self._condition:
            assert self._condition.wait_for(lambda: predicate(self.updates), timeout)

    def transitions(self) -> list[tuple[str, str]]:
        """Distinct consecutive (step, state) pairs; heartbeats collapse."""
        result: list[tuple[str, str]] = []
        for update in self.updates:
            pair = (update.step.value, update.state.value)
            if not result or result[-1] != pair:
                result.append(pair)
        return result


def heartbeat_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == HEARTBEAT_THREAD_NAME]


def unexpected(*_args, **_kwargs):
    pytest.fail("a step after the failure ran")


def test_failing_compress_fails_compress_and_skips_every_later_step() -> None:
    sink = Sink()
    steps = ProcessingSteps(sink, RUNNER_STEPS, heartbeat_seconds=NO_HEARTBEAT)
    steps.announce()

    def compress() -> None:
        raise RuntimeError(SECRET)

    with pytest.raises(RuntimeError, match=SECRET):
        run_post_session_pipeline(
            Path("/synthetic/session"),
            progress_callback=lambda _message: None,
            compress_fn=compress,
            diarize_fn=unexpected,
            speaker_review_hook=unexpected,
            summarize_fn=unexpected,
            review_fn=unexpected,
            step_callback=steps,
        )

    pending = [(s.value, "pending") for s in RUNNER_STEPS]
    assert sink.transitions() == [
        *pending,
        ("compress", "running"),
        ("compress", "failed"),
        ("diarize", "skipped"),
        ("speaker_review", "skipped"),
        ("generate", "skipped"),
        ("review", "skipped"),
        ("publish", "skipped"),
    ]
    failed = sink.updates[len(pending) + 1]
    assert failed.error == "RuntimeError during compress"
    assert (failed.index, failed.total) == (1, len(RUNNER_STEPS))
    assert all(SECRET not in str(u.to_payload()) for u in sink.updates)
    assert all(u.error is None for u in sink.updates if u is not failed)
    assert [u.index for u in sink.updates[:6]] == [1, 2, 3, 4, 5, 6]
    assert not heartbeat_threads()


def test_owner_stop_ends_active_and_later_steps_skipped_not_failed() -> None:
    sink = Sink()
    steps = ProcessingSteps(
        sink,
        RUNNER_STEPS,
        stop_errors=(NativePipelineControlRequestedError,),
        heartbeat_seconds=NO_HEARTBEAT,
    )

    def diarize():
        raise NativePipelineControlRequestedError("skip")

    with pytest.raises(NativePipelineControlRequestedError):
        run_post_session_pipeline(
            Path("/synthetic/session"),
            progress_callback=lambda _message: None,
            compress_fn=lambda: None,
            diarize_fn=diarize,
            summarize_fn=unexpected,
            step_callback=steps,
        )
    assert sink.transitions()[-5:] == [
        ("diarize", "skipped"),
        ("speaker_review", "skipped"),
        ("generate", "skipped"),
        ("review", "skipped"),
        ("publish", "skipped"),
    ]
    assert all(u.state is not State.FAILED for u in sink.updates)
    assert {u.detail for u in sink.updates[-5:]} == {STOP_REQUESTED}


def test_quick_stop_and_unused_hooks_report_skipped_steps() -> None:
    sink = Sink()
    steps = ProcessingSteps(sink, RUNNER_STEPS, heartbeat_seconds=NO_HEARTBEAT)
    messages: list[str] = []
    result = run_post_session_pipeline(
        Path("/synthetic/session"),
        progress_callback=messages.append,
        summarize_fn=unexpected,
        skip_summary=True,
        step_callback=steps,
    )
    assert result.skipped and messages == ["Summary skipped (quick quit)."]
    assert [(u.step, u.state, u.detail) for u in sink.updates] == [
        (Step.COMPRESS, State.SKIPPED, NOT_NEEDED),
        *[
            (step, State.SKIPPED, SUMMARY_SKIPPED)
            for step in (Step.DIARIZE, Step.SPEAKER_REVIEW, Step.GENERATE, Step.REVIEW)
        ],
    ]


@pytest.mark.parametrize("outcome", ["returns", "raises"])
def test_twelve_second_generate_heartbeats_with_rising_elapsed(outcome) -> None:
    clock, sink = FakeClock(), Sink()
    steps = ProcessingSteps(sink, RUNNER_STEPS, heartbeat_seconds=0.01, clock=clock)

    def beat_at(seconds: float) -> None:
        clock.now = 100.0 + seconds
        sink.wait_for(
            lambda updates: any(
                u.step is Step.GENERATE
                and u.state is State.RUNNING
                and u.elapsed_s >= seconds
                for u in updates
            )
        )

    def generate() -> Path:
        assert heartbeat_threads()
        beat_at(5.0)
        beat_at(10.0)
        clock.now = 112.0
        if outcome == "raises":
            raise ValueError(SECRET)
        return Path("/synthetic/summary.md")

    def run() -> object:
        return run_post_session_pipeline(
            Path("/synthetic/session"),
            progress_callback=lambda _message: None,
            summarize_fn=generate,
            step_callback=steps,
        )

    if outcome == "raises":
        with pytest.raises(ValueError):
            run()
    else:
        assert run().summary_path == Path("/synthetic/summary.md")
    generate_updates = [u for u in sink.updates if u.step is Step.GENERATE]
    first, last = generate_updates[0], generate_updates[-1]
    beats = generate_updates[1:-1]
    assert first.state is State.RUNNING and first.elapsed_s == 0.0
    assert all(u.state is State.RUNNING for u in beats)
    elapsed = [u.elapsed_s for u in beats]
    assert elapsed == sorted(elapsed)
    assert {5.0, 10.0} <= set(elapsed)
    assert len([u for u in beats if u.elapsed_s > 0]) >= 2
    if outcome == "raises":
        assert last.state is State.FAILED
        assert last.error == "ValueError during generate"
    else:
        assert last.state is State.DONE
    assert last.elapsed_s == 12.0
    assert not heartbeat_threads()
    count = len(sink.updates)
    clock.now = 200.0
    threading.Event().wait(0.05)
    assert len(sink.updates) == count, "a heartbeat followed the terminal event"


def test_decision_wait_shows_waiting_and_heartbeats_while_blocked() -> None:
    clock, sink = FakeClock(), Sink()
    steps = ProcessingSteps(sink, [Step.REVIEW], heartbeat_seconds=0.01, clock=clock)
    with steps.step(Step.REVIEW):
        with steps.waiting():
            clock.now = 106.0
            sink.wait_for(
                lambda updates: any(
                    u.state is State.WAITING and u.elapsed_s == 6.0 for u in updates
                )
            )
        clock.now = 107.0
    assert sink.transitions() == [
        ("review", "running"),
        ("review", "waiting"),
        ("review", "running"),
        ("review", "done"),
    ]
    assert sink.updates[-1].elapsed_s == 7.0
    assert not heartbeat_threads()


def test_failing_sink_never_changes_the_pipeline_outcome() -> None:
    def broken(_update) -> None:
        raise OSError("sink unavailable")

    steps = ProcessingSteps(broken, RUNNER_STEPS, heartbeat_seconds=NO_HEARTBEAT)
    steps.announce()
    result = run_post_session_pipeline(
        Path("/synthetic/session"),
        progress_callback=lambda _message: None,
        summarize_fn=lambda: Path("/synthetic/summary.md"),
        step_callback=steps,
    )
    assert result.summary_path == Path("/synthetic/summary.md")


def test_inert_tracker_and_close_backstop() -> None:
    inert = ProcessingSteps()
    with inert.step(Step.COMPRESS):
        pass
    inert.close(RuntimeError())
    assert not heartbeat_threads()

    sink = Sink()
    steps = ProcessingSteps(sink, RUNNER_STEPS, heartbeat_seconds=NO_HEARTBEAT)
    steps.start(Step.GENERATE)
    steps.close(KeyError(SECRET))
    steps.close()
    assert sink.transitions()[:2] == [("generate", "running"), ("generate", "failed")]
    assert sink.updates[1].error == "KeyError during generate"
    assert {u.state for u in sink.updates[2:]} == {State.SKIPPED}
    assert len(sink.updates) == 1 + len(RUNNER_STEPS)
    assert not heartbeat_threads()


def test_update_validation_and_exact_wire_payload() -> None:
    with pytest.raises(ValueError, match="error is required"):
        ProcessingStepUpdate(Step.COMPRESS, State.FAILED, 2, 7)
    with pytest.raises(ValueError, match="error is required"):
        ProcessingStepUpdate(Step.COMPRESS, State.DONE, 2, 7, error="x")
    with pytest.raises(ValueError, match="index"):
        ProcessingStepUpdate(Step.COMPRESS, State.DONE, 8, 7)
    with pytest.raises(ValueError, match="detail"):
        ProcessingStepUpdate(Step.COMPRESS, State.DONE, 2, 7, detail="x" * 201)
    with pytest.raises(ValueError, match="elapsed_s"):
        ProcessingStepUpdate(Step.COMPRESS, State.DONE, 2, 7, elapsed_s=-1.0)

    class Emitter(EventsStateMixin):
        def _emit(self, name, **payload):
            return RuntimeEvent(1, name, RuntimeState.PROCESSING, 0.0, payload)

    update = ProcessingStepUpdate(
        Step.GENERATE, State.FAILED, 5, 7, elapsed_s=12.0, error="X during generate"
    )
    message = Emitter().emit_processing_step(update).to_message()
    assert message["event"] == EventName.PROCESSING_STEP.value == "processing_step"
    assert message["state"] == "processing"
    assert message["payload"] == {
        "step": "generate",
        "state": "failed",
        "index": 5,
        "total": 7,
        "detail": "",
        "elapsed_s": 12.0,
        "error": "X during generate",
    }
    assert [s.value for s in PROCESSING_STEP_ORDER] == [
        "admission",
        "compress",
        "diarize",
        "speaker_review",
        "generate",
        "review",
        "publish",
    ]


# ---------------------------------------------------------------------------
# Owner wiring: capture_executor/postprocessing.py -> run_native_pipeline
# ---------------------------------------------------------------------------

OWNER_ID = "synthetic-owner"


class FakeSession:
    def __init__(self, path: Path) -> None:
        self.session_dir = path
        self.released = 0

    def stamp_active_phase(self, _phase) -> None:
        pass

    def release_active_marker(self) -> None:
        self.released += 1

    def audio_path_for_segment(self, _segment) -> Path:
        return self.session_dir / "audio.wav"

    def audio_sys_path_for_segment(self, _segment) -> Path:
        return self.session_dir / "audio_sys.wav"


@pytest.fixture
def native_owner(tmp_path, monkeypatch):
    """A capture owner whose run reaches run_native_pipeline with stub backends."""
    from scarecrow.capture_executor import CaptureExecutor
    from scarecrow.capture_executor.postprocessing import PostprocessingMixin
    from scarecrow.capture_preferences import CapturePreferencesStore
    from scarecrow.recording_document_store import RecordingDocumentStore

    directory = tmp_path / "recording"
    directory.mkdir()
    # Native diarization runs only when a transcript exists.
    (directory / "transcript.jsonl").write_text(
        '{"type": "transcript", "text": "synthetic"}\n'
    )
    session = FakeSession(directory)
    sink, decisions, completed = Sink(), [], []
    finished = threading.Event()
    job = SimpleNamespace(
        selection=SimpleNamespace(receipt=SimpleNamespace(owner_id=OWNER_ID)),
        to_payload=lambda: {"synthetic": True},
    )
    admission = SimpleNamespace(
        to_dict=lambda: {"recording_id": directory.name, "job": {"synthetic": True}}
    )
    generated = SimpleNamespace(
        code="ok", version=SimpleNamespace(version_id="v1"), selection="selected"
    )

    def speaker_review(_dir, _segments, _events, *, request_decision):
        request_decision("speaker", "Name the synthetic speaker", request_id="s1")

    def review(_store, _admission, _owner, path, *, request_decision, **_kwargs):
        request_decision("summary", "Review the synthetic summary", request_id="r1")
        return path

    legacy, admit, versions = (
        "scarecrow.legacy_summary.pipeline",
        "scarecrow.native_runtime.summary_admission",
        "scarecrow.native_runtime.summary_versions",
    )
    for target, value in {
        f"{legacy}.deliberate_legacy_default": lambda *_a, **_k: False,
        f"{admit}.capture_summary_job": lambda *_a, **_k: job,
        f"{admit}.persist_summary_job_snapshot": lambda *_a: None,
        f"{admit}.qualify_summary_job": lambda j, *_a, **_k: j,
        f"{versions}.prepare_pipeline_admission": lambda *_a, **_k: admission,
        f"{versions}.SummaryJob": SimpleNamespace(from_payload=lambda _p: job),
        f"{versions}.persist_admission": lambda *_a: {"admission_id": "a1"},
        f"{versions}.generate_summary_version": lambda *_a, **_k: generated,
        f"{versions}.version_reference": lambda *_a: {"version_id": "v1"},
        f"{versions}.reference_path": lambda *_a: directory / "summary.md",
        "scarecrow.diarizer.diarize_session": lambda *_a, **_k: True,
        "scarecrow.diarizer.read_events": lambda _path: [],
        "scarecrow.speaker_review.review_speakers_with_decisions": speaker_review,
        "scarecrow.pipeline.review_version": review,
    }.items():
        monkeypatch.setattr(target, value)

    def request_decision(kind, *_args, **_kwargs):
        decisions.append((kind, sink.updates[-1].state))
        return SimpleNamespace(accepted=True, note=None, value="accept")

    runtime = SimpleNamespace(
        component_processing_owner=SimpleNamespace(owner_id=OWNER_ID),
        component_selection_snapshot=lambda: None,
        document_store=RecordingDocumentStore(tmp_path),
        decision_adapter=SimpleNamespace(),
        request_decision=request_decision,
        emit_status=lambda *_a, **_k: None,
        emit_processing_step=sink,
    )

    class Executor(PostprocessingMixin, CaptureExecutor):
        control: str | None = None

        @property
        def post_processing_pending(self):
            return self._post_processing_pending

        def processing_control(self):
            return self.control

    owner = Executor(
        preferences_store=CapturePreferencesStore(tmp_path / "worker-prefs.json")
    )
    owner._session, owner._runtime = session, runtime
    owner._lock = threading.RLock()
    owner._post_processing_pending = owner._postprocessing_resumable = True
    owner._pipeline_thread = None
    owner._pipeline_retry_requested = False
    owner._segment, owner._sys_audio, owner.skip_summary = 1, False, False
    owner._default_cfg = lambda: SimpleNamespace(
        OBSIDIAN_VAULT_DIR=None,
        SUMMARIZER_OUTPUT_BUDGET=128,
        SUMMARIZER_CHARS_PER_TOKEN=4,
    )

    def on_complete(*args, **kwargs):
        completed.append((args, kwargs))
        finished.set()

    def start():
        assert owner.begin_postprocessing(on_complete)
        assert finished.wait(5.0)
        thread = owner._pipeline_thread
        if thread is not None:
            thread.join(2.0)
        return completed[0]

    return SimpleNamespace(
        owner=owner, session=session, sink=sink, decisions=decisions, start=start
    )


def test_native_run_emits_admission_then_compress_diarize_generate(
    native_owner,
) -> None:
    (success, error), _ = native_owner.start()
    assert (success, error) == (True, None)
    assert native_owner.session.released == 1
    pending = [(step.value, "pending") for step in PROCESSING_STEP_ORDER]
    assert native_owner.sink.transitions() == [
        *pending,
        ("admission", "running"),
        ("admission", "done"),
        # The unread FLAC derivative step was removed (AUDIT-20261018-DATA-SAFETY);
        # the wire step stays and reports skipped.
        ("compress", "skipped"),
        ("diarize", "running"),
        ("diarize", "done"),
        ("speaker_review", "running"),
        ("speaker_review", "waiting"),
        ("speaker_review", "running"),
        ("speaker_review", "done"),
        ("generate", "running"),
        ("generate", "done"),
        ("review", "running"),
        ("review", "waiting"),
        ("review", "running"),
        ("review", "done"),
        ("publish", "running"),
        ("publish", "done"),
    ]
    assert native_owner.decisions == [
        ("speaker", State.WAITING),
        ("summary", State.WAITING),
    ]
    assert {u.total for u in native_owner.sink.updates} == {7}
    assert not heartbeat_threads()


def test_admission_failure_is_content_free_and_skips_later_steps(
    native_owner, monkeypatch
) -> None:
    from scarecrow.native_runtime import summary_versions

    def broken(*_args, **_kwargs):
        raise ValueError(SECRET)

    monkeypatch.setattr(summary_versions, "prepare_pipeline_admission", broken)
    (success, error), _ = native_owner.start()
    assert success is False and "immutable admission" in error
    pending = len(PROCESSING_STEP_ORDER)
    assert native_owner.sink.transitions()[pending:] == [
        ("admission", "running"),
        ("admission", "failed"),
        *[(step.value, "skipped") for step in PROCESSING_STEP_ORDER[1:]],
    ]
    failed = [u for u in native_owner.sink.updates if u.state is State.FAILED]
    assert [u.error for u in failed] == ["ValueError during admission"]
    assert all(SECRET not in str(u.to_payload()) for u in native_owner.sink.updates)
    assert native_owner.session.released == 0
    assert not heartbeat_threads()


def test_summary_model_timeout_fails_generate_step_visibly(
    native_owner, monkeypatch
) -> None:
    timed_out = SimpleNamespace(
        code="generation_timeout", version=None, selection="unknown"
    )
    monkeypatch.setattr(
        "scarecrow.native_runtime.summary_versions.generate_summary_version",
        lambda *_a, **_k: timed_out,
    )
    (success, _error), _ = native_owner.start()
    assert success is False
    assert native_owner.sink.transitions()[-4:] == [
        ("generate", "running"),
        ("generate", "failed"),
        ("review", "skipped"),
        ("publish", "skipped"),
    ]
    failed = [u for u in native_owner.sink.updates if u.state is State.FAILED]
    assert [u.error for u in failed] == ["SummaryTimeoutError during generate"]
    assert [u.detail for u in failed] == ["the summary model timed out"]
    assert native_owner.session.released == 0
    assert not heartbeat_threads()


def test_owner_skip_request_ends_steps_skipped_before_completion(
    native_owner, monkeypatch
) -> None:
    def diarize_then_skip(*_args, **_kwargs):
        native_owner.owner.control = "skip"
        return True

    monkeypatch.setattr("scarecrow.diarizer.diarize_session", diarize_then_skip)
    monkeypatch.setattr(
        type(native_owner.owner),
        "finish_processing_control",
        lambda self, action: self.complete_postprocessing(),
    )
    (success, error), flags = native_owner.start()
    assert (success, error) == (True, None) and flags["processing_skipped"]
    updates = native_owner.sink.updates
    assert all(u.state is not State.FAILED for u in updates)
    tail = native_owner.sink.transitions()[-5:]
    assert tail == [(step.value, "skipped") for step in PROCESSING_STEP_ORDER[2:]]
    assert {u.detail for u in updates[-5:]} == {STOP_REQUESTED}
    assert not heartbeat_threads()


def test_discard_during_gap_fill_is_applied_never_published(
    native_owner, monkeypatch
) -> None:
    """A control that ends the after-Stop gap fill still reaches its branch."""
    seen: list[bool] = []

    def gap_fill(_session_dir, *, progress, cancelled):
        native_owner.owner.control = "discard"
        seen.append(cancelled())

    applied: list[str] = []
    monkeypatch.setattr("scarecrow.gap_fill_job.run_after_stop_hook", gap_fill)
    monkeypatch.setattr(
        type(native_owner.owner),
        "finish_processing_control",
        lambda self, action: applied.append(action),
    )
    (success, error), flags = native_owner.start()
    assert (success, error) == (True, None) and flags["discarded"]
    assert seen == [True] and applied == ["discard"]
    assert native_owner.session.released == 0
    assert ("publish", "running") not in native_owner.sink.transitions()


@pytest.mark.parametrize("action", ["skip", "discard"])
def test_control_during_prior_context_release_hook_is_applied(
    native_owner, monkeypatch, action
) -> None:
    """Controls arriving in the second release hook reach the handler."""
    requested: list[str] = []
    applied: list[str] = []

    def write_after_release(*_args, **_kwargs):
        assert native_owner.session.released == 1
        native_owner.owner.control = action
        requested.append(action)

    monkeypatch.setattr(
        "scarecrow.prior_context.signature.write_after_release", write_after_release
    )
    monkeypatch.setattr(
        type(native_owner.owner),
        "finish_processing_control",
        lambda _self, value: applied.append(value),
    )
    (success, error), flags = native_owner.start()

    assert (success, error) == (True, None)
    assert requested == applied == [action]
    assert flags["processing_skipped"] is (action == "skip")
    assert flags["discarded"] is (action == "discard")
    assert native_owner.session.released == 1
    assert native_owner.sink.transitions()[-1] == ("publish", "skipped")


@pytest.mark.parametrize(
    ("code", "phrase"),
    [
        ("truncated_output", "the model reply was cut off at its length limit"),
        (
            "interrupted_admission",
            "an earlier attempt was interrupted; process again to retry",
        ),
        ("generation_in_progress", "another summary attempt is already running"),
        ("private text from an exception", "the summary model failed"),
    ],
)
def test_incomplete_summary_fails_generate_step_with_its_reason(
    native_owner, monkeypatch, code, phrase
) -> None:
    outcome = SimpleNamespace(code=code, version=None, selection="unknown")
    monkeypatch.setattr(
        "scarecrow.native_runtime.summary_versions.generate_summary_version",
        lambda *_a, **_k: outcome,
    )
    (success, _error), _ = native_owner.start()
    assert success is False
    failed = [u for u in native_owner.sink.updates if u.state is State.FAILED]
    assert [(u.step.value, u.detail) for u in failed] == [("generate", phrase)]
    assert [u.error for u in failed] == ["SummaryIncompleteError during generate"]
    assert all("private" not in str(u.to_payload()) for u in native_owner.sink.updates)


def test_untyped_failure_clears_the_running_detail() -> None:
    sink = Sink()
    steps = ProcessingSteps(sink, RUNNER_STEPS, heartbeat_seconds=NO_HEARTBEAT)
    steps.announce()
    steps.start("diarize", detail="finding speakers")
    steps.fail("diarize", RuntimeError(SECRET))
    failed = [u for u in sink.updates if u.state is State.FAILED]
    assert [(u.detail, u.error) for u in failed] == [
        ("", "RuntimeError during diarize")
    ]
