"""Append-only live summary: stamped items, rewrite triggers, pass B gating, throttle.

Every generator is fake (no GGUF, no real signals). Ordinary refreshes send the
read-only summary plus only the new stamped lines and append the returned items;
only a human reassignment or rejoin of an included line rewrites the summary;
pass B runs only when the annotation projection changes; and each pass waits
``DUTY_FACTOR`` times the previous pass's unsuspended duration.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from scarecrow.live_speaker_labels import append_op
from scarecrow.live_summary import DUTY_FACTOR, LiveSummaryScheduler
from scarecrow.live_summary_sections import (
    append_new_items,
    format_stamp,
    parse_stamp_prefix,
    stamp_sections,
)
from tests.test_live_summary import (
    FakeChild,
    FakeDetector,
    FakeTranscriber,
    Signals,
    append_event,
    batch,
    make_session,
    note_event,
    pass_a_prompts,
    pass_b_prompts,
    rewrite_prompts,
    scheduler_for,
    sections,
    sidecar,
    start,
    wait_for,
    words,
)


def line(text: str, elapsed: float, source: str = "mic") -> dict[str, object]:
    return {"type": "transcript", "text": text, "source": source, "elapsed": elapsed}


def answer(**lists: list[str]) -> str:
    payload = batch(lists.pop("overview_add", ""))
    payload.update(lists)
    return json.dumps(payload)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self.now += seconds


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_stamp_helpers() -> None:
    assert format_stamp(0) == "0:00"
    assert format_stamp(4502.7) == "75:02"
    assert parse_stamp_prefix("[1:05] Ship it") == (65.0, "Ship it")
    assert parse_stamp_prefix("[1:02:05] Late") == (3725.0, "Late")
    assert parse_stamp_prefix("No stamp") == (None, "No stamp")


def test_append_dedupes_and_extends_overview() -> None:
    state, added = append_new_items(
        None,
        json.loads(
            answer(
                overview_add="Budget review.",
                key_points=["Budget is $40k", "budget is $40K."],
            )
        ),
        12.0,
    )
    assert state["key_points"] == [{"text": "Budget is $40k", "t": 12.0}]
    assert added["key_points"] == [{"text": "Budget is $40k", "t": 12.0}]
    state, added = append_new_items(
        state,
        json.loads(
            answer(
                overview_add="Hiring next.", key_points=["Budget is $40k", "Hire two"]
            )
        ),
        30.0,
    )
    assert [i["text"] for i in state["key_points"]] == ["Budget is $40k", "Hire two"]
    assert state["key_points"][1]["t"] == 30.0
    assert state["overview"] == "Budget review. Hiring next."


def test_rewrite_items_fall_back_to_known_or_latest_stamp() -> None:
    previous = {
        "overview": "",
        "key_points": [{"text": "Dup text", "t": 12.0}],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
    }
    parsed = sections("o")
    parsed["key_points"] = ["[1:05] Stamped point", "dup text.", "Brand new"]
    stamped = stamp_sections(parsed, previous, 50.0)
    assert stamped["key_points"] == [
        {"text": "Stamped point", "t": 65.0},
        {"text": "dup text.", "t": 12.0},
        {"text": "Brand new", "t": 50.0},
    ]


# ---------------------------------------------------------------------------
# Scheduler behavior
# ---------------------------------------------------------------------------


def test_ordinary_refresh_sends_only_new_stamped_lines(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    child = FakeChild(
        [
            answer(overview_add="Kickoff.", key_points=["FIRST_POINT"]),
            answer(key_points=["SECOND_POINT", "first_point"]),
        ]
    )
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, line("EARLY " + words(75), 12.0))
        wait_for(lambda: events)
        append_event(directory, line("LATER " + words(75), 95.0))
        wait_for(lambda: len(events) == 2)
        prompts = pass_a_prompts(child)
        assert "[0:12] [S:ls:mic] EARLY" in prompts[0]
        assert "EARLY" not in prompts[1]  # earlier lines are not resent
        assert "[1:35] [S:ls:mic] LATER" in prompts[1]
        assert "- [0:12] FIRST_POINT" in prompts[1]  # read-only summary
        document = sidecar(directory)
        assert document["schema"] == 2
        assert document["sections"]["key_points"] == [
            {"text": "FIRST_POINT", "t": 12.0},
            {"text": "SECOND_POINT", "t": 95.0},
        ]
        for key in ("key_points", "decisions", "action_items", "open_questions"):
            for item in document["sections"][key] + document["stored_state"][key]:
                assert set(item) == {"text", "t"}
                assert isinstance(item["t"], float)
        assert pass_b_prompts(child) == []  # no annotations, no pass B
        assert rewrite_prompts(child) == []
    finally:
        scheduler.end()


def _run_ops(tmp_path: Path, ops: list[dict[str, object]]) -> FakeChild:
    tmp_path.mkdir(parents=True, exist_ok=True)
    directory = make_session(tmp_path)
    child = FakeChild()
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, line("alpha bravo " + words(75), 0.0))
        wait_for(lambda: events)
        for op in ops:
            append_op(directory, op)
        wait_for(lambda: scheduler._seen_ops == len(ops))
        append_event(directory, line(words(75), 40.0, source="sys"))
        wait_for(lambda: len(events) >= 2 and len(child.prompts) >= 2)
        time.sleep(0.1)
    finally:
        scheduler.end()
    return child


def test_assign_and_unsplit_each_rewrite_once(tmp_path: Path) -> None:
    assign = {
        "op": "assign",
        "entry_id": "line_0",
        "speaker_id": "ls:9",
        "scope": "turn",
    }
    child = _run_ops(tmp_path / "assign", [assign])
    assert len(rewrite_prompts(child)) == 1
    assert "[0:00] [S:ls:9] alpha bravo" in rewrite_prompts(child)[0]
    child = _run_ops(tmp_path / "unsplit", [{"op": "unsplit", "entry_id": "line_0"}])
    assert len(rewrite_prompts(child)) == 1


def test_detect_split_label_merge_never_rewrite(tmp_path: Path) -> None:
    child = _run_ops(
        tmp_path,
        [
            {
                "op": "detect",
                "entry_id": "line_0",
                "speaker_id": "ls:2",
                "name": "Speaker 2",
                "confidence": 0.9,
            },
            {"op": "split", "entry_id": "line_0", "at_words": [1]},
            {"op": "label", "speaker_id": "ls:2", "name": "Alice"},
            {"op": "merge", "from_speaker_id": "ls:2", "into_speaker_id": "ls:mic"},
        ],
    )
    assert rewrite_prompts(child) == []
    assert len(pass_a_prompts(child)) == 2


def test_pass_b_runs_once_per_annotation_change(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    annotated = sections("WITH_NOTE")
    annotated["key_points"] = ["[0:05] Noted point"]
    child = FakeChild(
        [
            answer(key_points=["First"]),
            json.dumps(annotated),
            answer(key_points=["APPENDED"]),
        ]
    )
    scheduler, _ = scheduler_for(child)
    events: list = []
    append_event(directory, note_event("A_NOTE"))
    start(scheduler, directory, events)
    try:
        append_event(directory, line(words(75), 5.0))
        wait_for(lambda: events)
        assert len(pass_b_prompts(child)) == 1
        assert events[0]["sections"]["overview"] == "WITH_NOTE"
        append_event(directory, line(words(75), 70.0))
        wait_for(lambda: len(events) == 2)
        assert len(pass_b_prompts(child)) == 1  # unchanged annotations: no pass B
        assert events[1]["sections"]["overview"] == "WITH_NOTE"
        assert events[1]["sections"]["key_points"] == [
            {"text": "Noted point", "t": 5.0},
            {"text": "APPENDED", "t": 70.0},
        ]
    finally:
        scheduler.end()


class _TimedChild(FakeChild):
    """Advances the fake clock while generating; optionally waits on a gate."""

    def __init__(self, clock: FakeClock, seconds: float, gate=None) -> None:
        super().__init__(gate=gate)
        self.clock, self.seconds = clock, seconds

    def generate(self, system_prompt, user_content, *, timeout=None):
        result = super().generate(system_prompt, user_content, timeout=timeout)
        self.clock.advance(self.seconds)
        return result


def _throttled(tmp_path: Path, child: FakeChild, clock: FakeClock, transcriber):
    scheduler = LiveSummaryScheduler(
        gguf_path=Path("model.gguf"),
        detector=FakeDetector(),
        transcriber=transcriber,
        spawn_fn=lambda _path: child,
        signal_fn=Signals(),
        clock=clock,
        poll_interval=0.01,
        refresh_interval=5.0,
        suspend_limit=1e9,
    )
    directory = make_session(tmp_path)
    events: list = []
    start(scheduler, directory, events)
    return scheduler, directory, events


def test_duty_throttle_waits_twice_the_active_duration(tmp_path: Path) -> None:
    assert DUTY_FACTOR == 2.0
    clock = FakeClock()
    child = _TimedChild(clock, 10.0)
    scheduler, directory, events = _throttled(tmp_path, child, clock, FakeTranscriber())
    try:
        append_event(directory, line(words(75), 0.0))
        wait_for(lambda: events and not scheduler._in_flight)  # throttle armed
        append_event(directory, line(words(75), 30.0))
        clock.advance(19.9)
        time.sleep(0.2)
        assert len(child.prompts) == 1  # 10 s active blocks the next 20 s
        clock.advance(0.2)
        wait_for(lambda: len(child.prompts) == 2)
    finally:
        scheduler.end()


def test_duty_throttle_excludes_suspended_time(tmp_path: Path) -> None:
    clock = FakeClock()
    gate = threading.Event()
    child = _TimedChild(clock, 4.0, gate=gate)
    transcriber = FakeTranscriber()
    scheduler, directory, events = _throttled(tmp_path, child, clock, transcriber)
    try:
        append_event(directory, line(words(75), 0.0))
        wait_for(lambda: child.prompts)
        transcriber.pending = 1
        wait_for(lambda: scheduler._child_stopped)
        clock.advance(6.0)  # suspended, not active
        transcriber.pending = 0
        wait_for(lambda: not scheduler._child_stopped)
        gate.set()  # 4 more seconds of generation
        wait_for(lambda: events and not scheduler._in_flight)  # throttle armed
        child.gate = None
        append_event(directory, line(words(75), 30.0))
        clock.advance(7.9)
        time.sleep(0.2)
        assert len(child.prompts) == 1  # 4 s active blocks 8 s, not 20 s
        clock.advance(0.2)
        wait_for(lambda: len(child.prompts) == 2)
    finally:
        scheduler.end()


def _assign(directory: Path, entry_id: str = "line_0") -> None:
    append_op(
        directory,
        {"op": "assign", "entry_id": entry_id, "speaker_id": "ls:9", "scope": "turn"},
    )


def test_failed_pass_b_after_rewrite_is_retried(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    child = FakeChild(
        [
            answer(key_points=["First"]),
            json.dumps(sections("WITH_NOTE")),
            json.dumps(sections("REWRITTEN")),
            "pass B garbage",  # invalid output keeps the child alive
            answer(key_points=["Later"]),
            json.dumps(sections("RETRY_OK")),
        ]
    )
    scheduler, _ = scheduler_for(child)
    events: list = []
    append_event(directory, note_event("A_NOTE"))
    start(scheduler, directory, events)
    try:
        append_event(directory, line(words(75), 0.0))
        wait_for(lambda: events)
        _assign(directory, "line_1")  # line_0 is the note
        wait_for(lambda: scheduler._seen_ops == 1)
        append_event(directory, line(words(75), 40.0))
        wait_for(lambda: len(events) == 2)
        assert len(rewrite_prompts(child)) == 1
        assert events[1]["status"] == "annotations_unavailable"
        assert events[1]["sections"]["overview"] == "REWRITTEN"
        append_event(directory, line(words(75), 80.0))
        wait_for(lambda: len(events) == 3)
        assert len(pass_b_prompts(child)) == 3  # the failed pass B is retried
        assert events[2]["status"] == "ok"
        assert events[2]["sections"]["overview"] == "RETRY_OK"
    finally:
        scheduler.end()


def test_assign_above_rebuild_ceiling_reports_attribution_may_lag(
    tmp_path: Path,
) -> None:
    directory = make_session(tmp_path)
    child = FakeChild()
    scheduler, _ = scheduler_for(child, max_rebuild_words=10)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, line(words(75), 0.0))
        wait_for(lambda: events)
        _assign(directory)
        wait_for(lambda: scheduler._seen_ops == 1)
        append_event(directory, line(words(75), 40.0))
        wait_for(lambda: len(events) == 2)
        assert rewrite_prompts(child) == []
        assert events[1]["status"] == "attribution_may_lag"
    finally:
        scheduler.end()


def test_non_finite_or_bool_elapsed_stamps_zero() -> None:
    from scarecrow.live_summary import _finite_elapsed

    for bad in (float("nan"), float("inf"), -float("inf"), True, -5, "12", None):
        assert _finite_elapsed(bad) == 0.0
    assert _finite_elapsed(75) == 75.0
    assert _finite_elapsed(12.5) == 12.5
