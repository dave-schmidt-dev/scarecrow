"""Tests for Task 4.3: wrap-up timer, closing-phrase cue, and wrap-up state."""

from __future__ import annotations

import ast
import json
import time
from pathlib import Path

from scarecrow import agenda_wrapup
from scarecrow.agenda import AgendaStore, CoverageStore, validate
from scarecrow.native_runtime import (
    CommandName,
    EventName,
    RuntimeCommand,
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
    agenda_handler,
    agenda_runtime,
)
from scarecrow.native_runtime.agenda_runtime import AgendaRuntime
from scarecrow.session import Session
from tests.helpers import wait_until

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "agenda" / "event_v1.json"


class _FakeResource:
    def __init__(self) -> None:
        self.peak_level = 0.0
        self.is_alive = True
        self.has_received_callback = True
        self.buffer_seconds = 0.0

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def pause(self, **_kwargs) -> None:
        pass

    def resume(self, **_kwargs) -> None:
        pass

    def ingest_frames(self, _frames) -> None:
        pass


class _FakeBatchSnapshot:
    pending_count = 0
    active_count = 0
    dropped = ((), 0)


class _FakeBatch:
    snapshot = _FakeBatchSnapshot()

    def poll_drain(self, _mic, _system, _elapsed) -> None:
        pass

    def pause_drain(self, _mic, _system, _elapsed) -> None:
        pass

    def flush_final(self, _mic, _system, *, include_ui: bool) -> None:
        assert include_ui is False

    def set_ignore_results(self, _value: bool) -> None:
        pass

    def shutdown(self, *, wait: bool) -> None:
        assert wait is True


class _FakeTranscriber:
    is_ready = True

    def bind(self, _bindings) -> None:
        pass

    def shutdown(self) -> None:
        pass


class _FakeScheduler:
    def __init__(self, *, mode: str | None = None, enabled: bool = True) -> None:
        self._mode = mode
        self.agenda_coverage_enabled = enabled
        self._child_failed = False
        self._unavailable_kinds: set[str] = set()

    def agenda_coverage_mode(self) -> str | None:
        return self._mode


def _make_runtime(tmp_path: Path):
    events: list = []
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_FakeTranscriber(),
        session_factory=Session,
        recorder_factory=lambda **_kwargs: _FakeResource(),
        aec_factory=lambda **_kwargs: _FakeResource(),
        batch_factory=lambda **_kwargs: _FakeBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(
        capture=owner, event_sink=events.append, recordings_root=tmp_path
    )
    return runtime, owner, events


def _start_recording(runtime: RuntimeCoordinator, tmp_path: Path) -> Path:
    reply = runtime.dispatch(
        RuntimeCommand(
            name=CommandName.START,
            request_id="start-wrapup",
            payload={"surface": "native", "recordings_dir": str(tmp_path)},
        )
    )
    assert reply.ok, reply.error
    return Path(runtime.capture.session_id)


def test_closing_cue_elapsed_threshold_word_boundaries_and_window() -> None:
    phrase = "Let's wrap up the meeting now."
    assert agenda_wrapup.closing_cue([(300.0, phrase)]) is False
    assert agenda_wrapup.closing_cue([(599.9, phrase)]) is False
    assert agenda_wrapup.closing_cue([(700.0, phrase)]) is True
    assert agenda_wrapup.closing_cue([(600.0, "WE'RE OUT OF TIME.")]) is True
    assert agenda_wrapup.closing_cue([(650.0, "Thanks, everyone!")]) is True
    assert agenda_wrapup.closing_cue([(650.0, "That\u2019s all for today.")]) is True

    # Word-boundary checks reject substring matches.
    assert agenda_wrapup.closing_cue([(700.0, "Please unwrap up the cable.")]) is False
    assert agenda_wrapup.closing_cue([(700.0, "Wrap updates are ready.")]) is False
    assert agenda_wrapup.closing_cue([(700.0, "Thanks everyones for coming.")]) is False

    # Phrases older than 120 s before the latest line are ignored; 120 s matches.
    assert (
        agenda_wrapup.closing_cue(
            [(500.0, "wrap up"), (700.0, "One more detail on deployment.")]
        )
        is False
    )
    assert (
        agenda_wrapup.closing_cue(
            [(580.0, "wrap up"), (700.0, "One more detail on deployment.")]
        )
        is True
    )


def test_recent_lines_drops_truncated_tail_and_caps_to_last_64_kib(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "transcript.jsonl"
    assert agenda_wrapup.recent_lines(tmp_path) == []

    lines = [
        json.dumps({"type": "session_start", "elapsed": 0.0}),
        json.dumps({"type": "transcript", "elapsed": 12.5, "text": "First whole line"}),
        json.dumps({"type": "divider", "elapsed": 15.0}),
        json.dumps(
            {"type": "transcript", "elapsed": 25.0, "text": "Second whole line"}
        ),
    ]
    truncated = '{"type": "transcript", "elapsed": 30.0, "text": "Truncated'
    transcript.write_text("\n".join(lines) + "\n" + truncated, encoding="utf-8")

    assert agenda_wrapup.recent_lines(tmp_path) == [
        (12.5, "First whole line"),
        (25.0, "Second whole line"),
    ]

    # Larger than 64 KiB: keeps only whole lines from the last 64 KiB tail.
    big_file = tmp_path / "big"
    big_file.mkdir()
    big_transcript = big_file / "transcript.jsonl"
    padding_line = (
        json.dumps({"type": "transcript", "elapsed": 5.0, "text": "p" * 200}) + "\n"
    )
    repeat_count = (agenda_wrapup.MAX_TAIL_BYTES // len(padding_line)) + 20
    tail_line = (
        json.dumps({"type": "transcript", "elapsed": 710.0, "text": "Final whole line"})
        + "\n"
    )
    big_transcript.write_bytes(
        (padding_line * repeat_count + tail_line + truncated).encode("utf-8")
    )

    recent = agenda_wrapup.recent_lines(big_file)
    assert recent
    assert recent[-1] == (710.0, "Final whole line")
    assert all(text in ("p" * 200, "Final whole line") for _, text in recent)


def test_evaluate_fires_time_once_and_skips_when_all_priority_covered(
    tmp_path: Path,
) -> None:
    doc = validate(
        {
            "schema": 1,
            "revision": 1,
            "planned_end": 1800.0,
            "items": [
                {
                    "id": "p1",
                    "text": "Confirm launch date",
                    "priority": True,
                    "manual": None,
                },
                {
                    "id": "p2",
                    "text": "Review staffing",
                    "priority": True,
                    "manual": "done",
                },
            ],
        }
    )
    store = CoverageStore(tmp_path)
    first = agenda_wrapup.evaluate(
        doc, {"p1": "mentioned", "p2": "not_started"}, store, now=1500.0, lines=()
    )
    assert first["reasons_fired"] == ["time"]
    assert first["uncovered"] == ["p1"]
    assert first["horizon_lag_seconds"] == 1500.0

    # Reload from disk and evaluate again: reason appears exactly once.
    reloaded = CoverageStore(tmp_path)
    second = agenda_wrapup.evaluate(
        doc, {"p1": "mentioned", "p2": "not_started"}, reloaded, now=1530.0, lines=()
    )
    assert second["reasons_fired"] == ["time"]
    assert reloaded.load()["reasons_fired"] == ["time"]

    # When every priority item is discussed or manually done, reasons_fired stays empty.
    covered_dir = tmp_path / "covered"
    covered_dir.mkdir()
    covered_store = CoverageStore(covered_dir)
    covered = agenda_wrapup.evaluate(
        doc,
        {"p1": "discussed", "p2": "not_started"},
        covered_store,
        now=1600.0,
        lines=[(1600.0, "Let's wrap up.")],
    )
    assert covered["reasons_fired"] == []
    assert covered["uncovered"] == []


def test_runtime_timer_emits_once_per_reason_with_coverage_off_and_stops_cleanly(
    tmp_path: Path,
) -> None:
    runtime, owner, events = _make_runtime(tmp_path)
    try:
        owner.live_summary_scheduler = None
        session_dir = _start_recording(runtime, tmp_path)
        assert owner.live_summary_scheduler is None
        owner._elapsed = 1520
        owner._started_at = time.monotonic() - 1520

        reply = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-1",
                payload={
                    "document": {
                        "schema": 1,
                        "planned_end": 1800.0,
                        "items": [
                            {
                                "id": "p1",
                                "text": "Confirm release checklist",
                                "priority": True,
                                "manual": None,
                            }
                        ],
                    },
                    "expected_revision": 0,
                },
            )
        )
        assert reply.ok, reply.error
        agenda_rt = owner.agenda_runtime
        assert agenda_rt is not None
        assert agenda_rt.coverage_mode() == "off"
        timer_thread = agenda_rt._timer_thread
        assert timer_thread is not None and timer_thread.is_alive()
        assert timer_thread.daemon is True

        # Speed up subsequent timer ticks for the test without waiting 15 s.
        agenda_rt._wrapup_interval = 0.02
        # Initial agenda_set emit has reasons_fired == [].
        assert len([e for e in events if e.name is EventName.AGENDA]) == 1
        assert events[-1].payload["wrap_up"]["reasons_fired"] == []

        # Restart timer with short interval so background thread ticks naturally.
        agenda_rt._timer_stop.set()
        timer_thread.join(timeout=2.0)
        agenda_rt._timer_thread = None
        agenda_rt.start_timer()
        timer_thread = agenda_rt._timer_thread
        assert timer_thread is not None

        wait_until(
            lambda: any(
                e.name is EventName.AGENDA
                and "time" in e.payload["wrap_up"]["reasons_fired"]
                for e in events
            ),
            timeout=2.0,
            interval=0.01,
        )

        # Give the background timer multiple extra ticks to verify no duplicate emits.
        time.sleep(0.1)
        agenda_events = [e for e in events if e.name is EventName.AGENDA]
        assert len(agenda_events) == 2

        timer_payload = agenda_events[1].payload
        assert timer_payload["coverage"] == "off"
        assert timer_payload["wrap_up"]["reasons_fired"] == ["time"]
        assert CoverageStore(session_dir).load()["reasons_fired"] == ["time"]

        # Key sets match event_v1.json fixture exactly.
        fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        assert set(timer_payload.keys()) == set(fixture.keys())
        assert set(timer_payload["items"][0].keys()) == set(fixture["items"][0].keys())
        assert set(timer_payload["wrap_up"].keys()) == set(fixture["wrap_up"].keys())

        # stop() returns within 2 s and joins the timer thread.
        started_stop = time.monotonic()
        agenda_rt.stop()
        elapsed_stop = time.monotonic() - started_stop
        assert elapsed_stop < 2.0
        assert not timer_thread.is_alive()
    finally:
        runtime.shutdown()


def test_runtime_paused_skips_evaluation_and_emits_zero_events(
    tmp_path: Path,
) -> None:
    runtime, owner, events = _make_runtime(tmp_path)
    try:
        _start_recording(runtime, tmp_path)
        owner._elapsed = 1520
        owner._started_at = time.monotonic() - 1520

        assert runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-pause",
                payload={
                    "document": {
                        "schema": 1,
                        "planned_end": 1800.0,
                        "items": [
                            {
                                "id": "p1",
                                "text": "Review budget",
                                "priority": True,
                                "manual": None,
                            }
                        ],
                    },
                    "expected_revision": 0,
                },
            )
        ).ok
        assert runtime.dispatch(
            RuntimeCommand(name=CommandName.PAUSE, request_id="p-1")
        ).ok
        events.clear()

        agenda_rt = owner.agenda_runtime
        assert agenda_rt is not None
        assert agenda_rt.tick_wrapup(now=1600.0) is None
        assert [e for e in events if e.name is EventName.AGENDA] == []
        assert agenda_rt.coverage_store.load()["reasons_fired"] == []
    finally:
        runtime.shutdown()


def test_runtime_with_scheduler_coverage_enabled_emits_coverage_on(
    tmp_path: Path,
) -> None:
    runtime, owner, events = _make_runtime(tmp_path)
    try:
        session_dir = _start_recording(runtime, tmp_path)
        owner.live_summary_scheduler = _FakeScheduler(mode="on", enabled=True)
        AgendaStore(session_dir).replace(
            {
                "schema": 1,
                "planned_end": 1800.0,
                "items": [
                    {
                        "id": "p1",
                        "text": "Verify rollout",
                        "priority": True,
                        "manual": None,
                    }
                ],
            },
            expected_revision=0,
        )
        agenda_rt = AgendaRuntime(
            session_dir,
            coordinator=runtime,
            session_id=str(session_dir),
            wrapup_interval=0.02,
        )
        owner.agenda_runtime = agenda_rt
        assert agenda_rt.coverage_mode() == "on"

        agenda_rt.start_timer()
        owner._elapsed = 1550
        owner._started_at = time.monotonic() - 1550

        wait_until(
            lambda: any(
                e.name is EventName.AGENDA
                and e.payload["coverage"] == "on"
                and e.payload["wrap_up"]["reasons_fired"] == ["time"]
                for e in events
            ),
            timeout=2.0,
            interval=0.01,
        )
        agenda_rt.stop()
        assert agenda_rt._timer_thread is None
    finally:
        runtime.shutdown()


def test_wrapup_has_no_scheduler_or_capture_priority_coupling() -> None:
    for mod in (agenda_wrapup, agenda_handler, agenda_runtime):
        tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.update(alias.name.split("."))
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.update(node.module.split("."))
        assert "thread_priority" not in imported
        assert "live_summary" not in imported
        assert "rotation" not in imported
