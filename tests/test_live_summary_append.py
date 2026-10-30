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
    _Line,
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
    return {
        "type": "transcript",
        "text": text,
        "source": source,
        "elapsed": elapsed,
        "words": [
            [elapsed + i * 0.1, elapsed + (i + 1) * 0.1, word]
            for i, word in enumerate(text.split())
        ],
    }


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
                key_points=["Budget is $40k", "The budget is $40k."],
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
            answer(overview_add="Kickoff.", key_points=["First point."]),
            answer(key_points=["Second point.", "The first point."]),
        ]
    )
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, line("EARLY " + words(75), 12.0))
        wait_for(lambda: events)
        initial_id = sidecar(directory)["sections"]["key_points"][0]["id"]
        append_event(directory, line("LATER " + words(75), 95.0))
        wait_for(lambda: len(events) == 2)
        prompts = pass_a_prompts(child)
        assert "[0:12] EARLY" in prompts[0]  # no mapped speaker, so no marker
        assert "EARLY" not in prompts[1]  # earlier lines are not resent
        assert "[1:35] LATER" in prompts[1]
        assert "[S:" not in prompts[1]
        assert "- [0:12] First point." in prompts[1]  # read-only summary
        document = sidecar(directory)
        assert document["schema"] == 2
        assert [
            {k: v for k, v in i.items() if k != "id"}
            for i in document["sections"]["key_points"]
        ] == [
            {"text": "First point.", "t": 12.0},
            {"text": "Second point.", "t": 95.0},
        ]
        assert document["sections"]["key_points"][0]["id"] == initial_id
        assert document["stored_state"]["key_points"][0]["id"] == initial_id
        for key in ("key_points", "decisions", "action_items", "open_questions"):
            for item in document["sections"][key] + document["stored_state"][key]:
                assert set(item) == {"id", "text", "t"}
                assert isinstance(item["t"], float)
        assert pass_b_prompts(child) == []  # no annotations, no pass B
        assert rewrite_prompts(child) == []
    finally:
        scheduler.end()


def test_ordinary_appends_reuse_active_context_and_names_without_replay(tmp_path):
    child = FakeChild(
        [answer(key_points=["New fact one"]), answer(key_points=["New fact two"])]
    )
    scheduler, _ = scheduler_for(child)
    scheduler._session_dir = tmp_path
    scheduler._stored_state = sections("Existing summary")
    scheduler._entries = [
        ("old", "mic"),
        ("new-1", "sys"),
        ("new-2", "mic"),
    ]
    scheduler._all_lines = [
        _Line("old", "mic", "Previously spoken transcript", 1.0),
        _Line("new-1", "sys", "The guest mentions the event.", 2.0),
        _Line("new-2", "mic", "The host asks a follow-up.", 3.0),
    ]
    scheduler._included_entries = {"old"}
    scheduler._pending_lines = [scheduler._all_lines[1]]
    scheduler._annotation_events = [
        note_event("Interview between AP and Matt Dinniman.", "ctx", "CONTEXT")
    ]
    scheduler._speaker_ops = [
        {
            "op": "label",
            "op_id": "label-ap",
            "ts": "2026-10-11T00:00:00Z",
            "speaker_id": "ls:mic",
            "name": "AP",
        },
        {
            "op": "label",
            "op_id": "label-matt",
            "ts": "2026-10-11T00:00:00Z",
            "speaker_id": "ls:sys",
            "name": "Matt",
        },
    ]
    generation = scheduler._generation

    assert scheduler._run_pass_a(
        generation, scheduler._stored_state, scheduler._pending_lines
    )
    assert scheduler._last_pass_a_name_map == {"ls:mic": "AP", "ls:sys": "Matt"}
    scheduler._pending_lines = [scheduler._all_lines[2]]
    assert scheduler._run_pass_a(
        generation, scheduler._stored_state, scheduler._pending_lines
    )
    assert scheduler._last_pass_a_name_map == {"ls:mic": "AP", "ls:sys": "Matt"}

    prompts = pass_a_prompts(child)
    assert len(prompts) == 2
    assert "Interview between AP and Matt Dinniman." in prompts[0]
    assert "Interview between AP and Matt Dinniman." in prompts[1]
    assert "'ls:sys': 'Matt'" in prompts[0]
    assert "'ls:mic': 'AP'" not in prompts[0]
    assert "'ls:mic': 'AP'" in prompts[1]
    assert "'ls:sys': 'Matt'" not in prompts[1]
    assert "The guest mentions the event." in prompts[0]
    assert "The guest mentions the event." not in prompts[1]
    assert "The host asks a follow-up." in prompts[1]
    assert "Previously spoken transcript" not in prompts[0]
    assert "Previously spoken transcript" not in prompts[1]
    assert scheduler._included_entries == {"old", "new-1", "new-2"}
    assert scheduler._pending_lines == []


def _run_ops(tmp_path: Path, ops: list[dict[str, object]]) -> FakeChild:
    tmp_path.mkdir(parents=True, exist_ok=True)
    directory = make_session(tmp_path)
    child = FakeChild()
    scheduler, _ = scheduler_for(child)
    events: list = []
    append_event(directory, line("alpha bravo " + words(75), 0.0))
    append_event(directory, line("Other source", 0.1, source="sys"))
    initial_ops = 0
    if any(op["op"] == "unsplit" for op in ops):
        append_op(directory, {"op": "split", "entry_id": "line_0", "at_words": [1]})
        initial_ops = 1
    start(scheduler, directory, events)
    try:
        wait_for(lambda: events)
        for op in ops:
            create = op.get("create_new", False)
            append_op(
                directory,
                {k: v for k, v in op.items() if k != "create_new"},
                create_new=create,
            )
        wait_for(lambda: scheduler._seen_ops == initial_ops + len(ops))
        append_event(directory, line(words(75), 40.0, source="sys"))
        # A label op may add an attribution prompt first; wait for the new
        # line's own pass A, not just any second prompt.
        wait_for(lambda: len(events) >= 2 and len(pass_a_prompts(child)) >= 2)
        time.sleep(0.1)
    finally:
        scheduler.end()
    return child


def test_assign_and_unsplit_never_rewrite_history(tmp_path: Path) -> None:
    assign = {
        "op": "assign",
        "entry_id": "line_0",
        "create_new": True,
        "scope": "turn",
    }
    child = _run_ops(tmp_path / "assign", [assign])
    assert rewrite_prompts(child) == []
    assert len(pass_a_prompts(child)) == 2
    assert "alpha bravo" not in pass_a_prompts(child)[-1]
    child = _run_ops(tmp_path / "unsplit", [{"op": "unsplit", "entry_id": "line_0"}])
    assert rewrite_prompts(child) == []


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
            {"op": "merge", "from_speaker_id": "ls:2", "into_speaker_id": "ls:sys"},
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
        items = events[1]["sections"]["key_points"]
        assert [(i["text"], i["t"]) for i in items] == [
            ("First", 5.0),
            ("APPENDED", 70.0),
            ("Noted point", 0.0),
        ]
        assert len({i["id"] for i in items}) == 3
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
        {"op": "assign", "entry_id": entry_id, "scope": "turn"},
        create_new=True,
    )


def test_reassignment_does_not_regenerate_unchanged_note(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    child = FakeChild(
        [
            answer(key_points=["First"]),
            json.dumps(sections("WITH_NOTE")),
            answer(key_points=["Later"]),
        ]
    )
    scheduler, _ = scheduler_for(child)
    events: list = []
    append_event(directory, note_event("A_NOTE"))
    start(scheduler, directory, events)
    try:
        append_event(directory, line(words(75), 0.0))
        wait_for(lambda: events)
        before = sidecar(directory)["sections"]
        _assign(directory, "line_1")
        wait_for(lambda: scheduler._seen_ops == 1)
        append_event(directory, line(words(75), 40.0))
        wait_for(lambda: len(pass_a_prompts(child)) == 2 and not scheduler._in_flight)
        assert rewrite_prompts(child) == []
        assert len(pass_b_prompts(child)) == 1
        after = sidecar(directory)
        assert after["sections"]["overview"] == before["overview"]
        assert after["sections"]["key_points"][0] == before["key_points"][0]
        assert after["sections"]["key_points"][-1]["t"] == 40.0
        assert after["warnings"] == ["attribution_may_lag"]
    finally:
        scheduler.end()


def test_assign_reports_session_sticky_attribution_may_lag(
    tmp_path: Path,
) -> None:
    directory = make_session(tmp_path)
    child = FakeChild()
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, line(words(75), 0.0))
        wait_for(lambda: events)
        _assign(directory)
        wait_for(lambda: scheduler._seen_ops == 1)
        append_event(directory, line(words(75), 40.0))
        wait_for(lambda: len(pass_a_prompts(child)) == 2 and not scheduler._in_flight)
        assert rewrite_prompts(child) == []
        assert sidecar(directory)["status"] == "attribution_may_lag"
    finally:
        scheduler.end()


def test_non_finite_or_bool_elapsed_stamps_zero() -> None:
    from scarecrow.live_summary import _finite_elapsed

    for bad in (float("nan"), float("inf"), -float("inf"), True, -5, "12", None):
        assert _finite_elapsed(bad) == 0.0
    assert _finite_elapsed(75) == 75.0
    assert _finite_elapsed(12.5) == 12.5
