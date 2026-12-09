"""Agenda coverage jobs on the live summary scheduler (Task 4.2).

Every test drives the real scheduler through the manual worker rig: a scripted
``FakeChild``, a fake clock, real ``AgendaStore``/``CoverageStore`` files in
``tmp_path`` and a real ``AgendaRuntime`` that builds the emitted events.
Transcript text is synthetic.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow import agenda_coverage
from scarecrow import session_layout as layout
from scarecrow.agenda import AgendaStore
from scarecrow.live_summary_sections import _Line
from scarecrow.native_runtime.agenda_runtime import AgendaRuntime
from scarecrow.runtime_protocol import EventName
from tests._live_summary_scheduler_rig import (
    FakeChild,
    manual_scheduler,
    words,
)

FIXTURE = Path(__file__).parent / "fixtures" / "agenda" / "event_v1.json"
AGENDA_DOC = {
    "items": [
        {"id": "a", "text": "Budget review", "priority": True},
        {"id": "b", "text": "Hiring plan", "priority": False},
    ]
}


def agenda_matches(*line_numbers: int, item: int = 1) -> str:
    return json.dumps({"matches": [{"item": item, "lines": list(line_numbers)}]})


class HookChild(FakeChild):
    """FakeChild that runs a one-shot hook while an agenda request is in flight."""

    def __init__(self, responses=None) -> None:
        super().__init__(responses)
        self.hook = None

    def generate(self, system_prompt, user_content, *, timeout=None):
        if system_prompt == agenda_coverage.AGENDA_SYSTEM and self.hook is not None:
            hook, self.hook = self.hook, None
            hook()
        return super().generate(system_prompt, user_content, timeout=timeout)


class Coordinator:
    """Records emitted runtime events like the bounded event lane."""

    def __init__(self) -> None:
        self.events: list[tuple[EventName, dict]] = []

    def _emit(self, name, **payload) -> None:
        self.events.append((name, payload))

    @property
    def agenda(self) -> list[dict]:
        return [p for n, p in self.events if n is EventName.AGENDA]


def agenda_prompts(env) -> list[str]:
    return [u for s, u in env.child.prompts if s == agenda_coverage.AGENDA_SYSTEM]


def make_env(tmp_path, monkeypatch, responses=(), *, with_agenda=True):
    rig = manual_scheduler(tmp_path, monkeypatch)
    child = HookChild(list(responses))
    rig.scheduler._spawn_fn = lambda _path: child
    coordinator = Coordinator()
    env = SimpleNamespace(
        rig=rig,
        child=child,
        scheduler=rig.scheduler,
        clock=rig.clock,
        directory=rig.directory,
        coordinator=coordinator,
        runtime=None,
        next_line=0,
    )
    if with_agenda:
        AgendaStore(rig.directory).replace(AGENDA_DOC, 0)
        env.runtime = AgendaRuntime(
            rig.directory,
            coordinator=coordinator,
            session_id=str(rig.directory),
            scheduler=rig.scheduler,
        )
        env.runtime.attach_scheduler()
    return env


def text_of(number: int) -> str:
    return " ".join(f"r{number}w{k}" for k in range(10))  # 10 words = 4.0 s


def add_lines(env, count: int, *, line_words=None) -> None:
    """Append synthetic lines to the transcript file and the scheduler."""
    scheduler = env.scheduler
    start = env.next_line
    env.next_line += count
    with open(env.directory / "transcript.jsonl", "a", encoding="utf-8") as handle:
        for number in range(start, start + count):
            event = {
                "type": "transcript",
                "source": "mic",
                "elapsed": float(number * 10),
                "text": text_of(number),
                "timestamp": "2026-12-07T00:00:00",
            }
            if line_words and number in line_words:
                event["words"] = line_words[number]
            handle.write(json.dumps(event) + "\n")
            scheduler._all_lines.append(
                _Line(f"line_{number}", "mic", text_of(number), float(number * 10))
            )
            scheduler._entries.append((f"line_{number}", "mic"))


def run_agenda(env) -> bool:
    """Start one scheduling pass; run the agenda worker if one was queued."""
    workers = env.rig.workers
    before = len(workers)
    env.scheduler._maybe_start_refresh()
    if len(workers) == before:
        return False
    workers.pop().run()
    return True


def coverage_path(env):
    return layout.AGENDA_COVERAGE.at(env.directory)


def append_op(env, op: dict) -> None:
    row = {"op_id": f"o-{op['op']}-{op['entry_id']}", "ts": 1.0, **op}
    with open(layout.SPEAKER_OPS.at(env.directory), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def test_valid_result_writes_citations_marks_batch_and_emits_discussed(
    tmp_path, monkeypatch
):
    env = make_env(
        tmp_path, monkeypatch, [agenda_matches(1, 2), agenda_matches(1, 2, 3, 4)]
    )
    add_lines(env, 2)
    assert run_agenda(env)

    events = env.coordinator.agenda
    assert len(events) == 1
    assert events[0]["coverage"] == "on"
    assert events[0]["items"][0]["state"] == "mentioned"  # 2 lines, 8 s
    cov = env.runtime.coverage_store.load()
    assert [r["entry_id"] for r in cov["citations"]["a"]] == ["line_0", "line_1"]
    assert {"line_0", "line_1"} <= set(cov["processed_entry_ids"])

    add_lines(env, 4)
    env.clock.advance(120)
    assert run_agenda(env)
    events = env.coordinator.agenda
    assert len(events) == 2
    item = events[1]["items"][0]
    assert (item["cited_count"], item["seconds"]) == (6, 24.0)
    assert item["state"] == "discussed"


def test_agenda_unavailable_emits_once_then_no_further_requests(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, [EOFError("gone")] * 3)
    add_lines(env, 3)
    for _ in range(3):
        assert run_agenda(env)
        env.clock.advance(60)
    assert env.scheduler._agenda_unavailable is True
    assert env.scheduler._child_failed is False

    run_agenda(env)
    run_agenda(env)  # reconcile runs on every pass but emits only once
    unavailable = [e for e in env.coordinator.agenda if e["coverage"] == "unavailable"]
    assert len(unavailable) == 1
    assert env.runtime.coverage_mode() == "unavailable"

    requests_before = len(agenda_prompts(env))
    add_lines(env, 3)
    env.clock.advance(120)
    assert not run_agenda(env)
    assert len(agenda_prompts(env)) == requests_before


@pytest.mark.parametrize("failure", [EOFError("gone"), "not json"])
def test_failed_agenda_request_is_not_retried_within_one_second(
    tmp_path, monkeypatch, failure
):
    env = make_env(tmp_path, monkeypatch, [failure, failure])
    add_lines(env, 2)
    assert run_agenda(env)
    assert len(agenda_prompts(env)) == 1
    assert env.scheduler._child_failed is False  # summary child stays usable

    env.clock.advance(0.9)
    assert not run_agenda(env)
    assert len(agenda_prompts(env)) == 1
    env.clock.advance(0.2)
    assert run_agenda(env)
    assert len(agenda_prompts(env)) == 2
    env.clock.advance(1.5)  # second failure backs off to 2 s
    assert not run_agenda(env)


def test_agenda_request_starts_within_two_summary_cycles_under_demand(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch)
    for _cycle in range(2):
        add_lines(env, 1)
        env.scheduler._pending_lines.append(env.scheduler._all_lines[-1])
        env.scheduler._pending_words = 10_000  # a summary is due every pass
        env.clock.advance(1)
        assert run_agenda(env)
        if agenda_prompts(env):
            break
    summary_cycles = [
        s for s, _ in env.child.prompts if s != agenda_coverage.AGENDA_SYSTEM
    ]
    assert summary_cycles, "a summary cycle ran first"
    assert agenda_prompts(env), "agenda request must start within two summary cycles"


def test_split_line_is_not_batched_again_and_keeps_its_citation(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1), '{"matches": []}'])
    split_words = [[0.0, 1.0, "alpha"], [1.0, 2.0, "beta"], [2.0, 3.0, "gamma"]]
    add_lines(env, 3, line_words={0: split_words})
    assert run_agenda(env)
    assert [
        r["entry_id"] for r in env.runtime.coverage_store.load()["citations"]["a"]
    ] == ["line_0"]

    scheduler = env.scheduler
    first = scheduler._all_lines[0]
    halves = [
        _Line("line_0~1", "mic", "alpha beta", first.elapsed),
        _Line("line_0~2", "mic", "gamma", first.elapsed + 2.0),
    ]
    scheduler._all_lines[0:1] = halves
    scheduler._projection_parents = {"line_0~1": "line_0", "line_0~2": "line_0"}
    append_op(env, {"op": "split", "entry_id": "line_0", "at_words": [2]})
    add_lines(env, 1)
    env.clock.advance(120)
    assert run_agenda(env)

    prompt = agenda_prompts(env)[1]
    assert "alpha beta" not in prompt and "gamma" not in prompt
    assert text_of(3) in prompt  # the one new line_3
    last = env.coordinator.agenda[-1]
    assert [e["entry_id"] for e in last["items"][0]["evidence"]] == ["line_0"]


def test_deleted_cited_line_yields_new_event_without_its_citation(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1, 2, 3)])
    add_lines(env, 3)
    assert run_agenda(env)
    emitted = len(env.coordinator.agenda)
    assert env.coordinator.agenda[-1]["items"][0]["cited_count"] == 3

    append_op(env, {"op": "exclude", "entry_id": "line_1"})
    del env.scheduler._all_lines[1]
    env.scheduler._maybe_start_refresh()

    assert len(env.coordinator.agenda) == emitted + 1
    evidence = env.coordinator.agenda[-1]["items"][0]["evidence"]
    assert "line_1" not in [e["entry_id"] for e in evidence]
    assert env.coordinator.agenda[-1]["items"][0]["cited_count"] == 2
    env.scheduler._maybe_start_refresh()
    assert len(env.coordinator.agenda) == emitted + 1  # no repeat emit


def test_result_for_a_removed_item_writes_no_citation(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1, 2)])
    add_lines(env, 2)
    store = env.runtime.agenda_store
    env.child.hook = lambda: store.replace(
        {"items": [{"id": "b", "text": "Hiring plan", "priority": False}]},
        store.load().revision,
    )
    assert run_agenda(env)

    cov = env.runtime.coverage_store.load()
    assert "a" not in cov["citations"]
    assert not cov["line_owner"]
    assert {"line_0", "line_1"} <= set(cov["processed_entry_ids"])


def test_text_edit_during_inference_drops_that_items_citation(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1, 2)])
    add_lines(env, 2)
    store = env.runtime.agenda_store

    def edit_item_text() -> None:
        store.replace(
            {
                "items": [
                    {"id": "a", "text": "Updated budget review", "priority": True},
                    {"id": "b", "text": "Hiring plan", "priority": False},
                ]
            },
            store.load().revision,
        )

    env.child.hook = edit_item_text
    assert run_agenda(env)

    cov = env.runtime.coverage_store.load()
    assert "a" not in cov["citations"]
    assert {"line_0", "line_1"} <= set(cov["processed_entry_ids"])


def test_manual_and_planned_end_edits_during_inference_keep_citation(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1, 2)])
    add_lines(env, 2)
    store = env.runtime.agenda_store

    def mark_item_and_change_planned_end() -> None:
        store.replace(
            {
                "items": [
                    {
                        "id": "a",
                        "text": "Budget review",
                        "priority": True,
                        "manual": "done",
                    },
                    {"id": "b", "text": "Hiring plan", "priority": False},
                ],
                "planned_end": 1800,
            },
            store.load().revision,
        )

    env.child.hook = mark_item_and_change_planned_end
    assert run_agenda(env)

    cov = env.runtime.coverage_store.load()
    assert [row["entry_id"] for row in cov["citations"]["a"]] == [
        "line_0",
        "line_1",
    ]


def test_abandoned_request_leaves_coverage_bytes_unchanged(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1), agenda_matches(1, 2)])
    add_lines(env, 1)
    assert run_agenda(env)
    before = coverage_path(env).read_bytes()

    def abandon() -> None:
        env.scheduler._abandoned_generation = env.scheduler._generation
        env.scheduler._abandoned_current = True

    add_lines(env, 1)
    env.clock.advance(120)
    env.child.hook = abandon
    events_before = len(env.coordinator.agenda)
    assert run_agenda(env)
    assert len(agenda_prompts(env)) == 2
    assert coverage_path(env).read_bytes() == before
    assert len(env.coordinator.agenda) == events_before
    assert env.scheduler._in_flight is False


def test_coverage_result_leaves_agenda_json_bytes_unchanged(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1, 2)])
    add_lines(env, 2)
    path = layout.AGENDA.at(env.directory)
    before = path.read_bytes()
    assert run_agenda(env)
    assert env.runtime.coverage_store.load()["citations"]
    assert path.read_bytes() == before


def test_env_switch_disables_agenda_requests(tmp_path, monkeypatch):
    monkeypatch.setenv("SCARECROW_AGENDA_COVERAGE", "0")
    env = make_env(tmp_path, monkeypatch)
    add_lines(env, 3)
    assert not run_agenda(env)
    env.clock.advance(120)
    assert not run_agenda(env)
    assert agenda_prompts(env) == []
    assert env.runtime.coverage_mode() == "off"


def test_after_stop_a_recording_without_agenda_has_no_agenda_traffic(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1)])
    add_lines(env, 1)
    assert run_agenda(env)
    requests, events = len(agenda_prompts(env)), len(env.coordinator.agenda)

    env.runtime.stop()
    scheduler = env.scheduler
    assert scheduler.agenda_coverage_mode() == "off"
    # Next recording on the same scheduler instance: new session, no agenda.
    second = tmp_path / "second"
    second.mkdir()
    (second / "transcript.jsonl").touch()
    scheduler._reset_state()
    scheduler._session_dir = second
    env.directory = second
    add_lines(env, 3)
    env.clock.advance(300)
    assert not run_agenda(env)
    assert len(agenda_prompts(env)) == requests
    assert len(env.coordinator.agenda) == events


def test_result_landing_after_stop_writes_and_emits_nothing(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1)])
    add_lines(env, 1)
    env.child.hook = env.runtime.stop
    assert run_agenda(env)
    assert not coverage_path(env).exists()
    assert env.coordinator.agenda == []


def test_result_landing_after_detach_writes_and_emits_nothing(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1)])
    add_lines(env, 1)
    env.child.hook = env.scheduler.detach_agenda  # store left open on purpose
    assert run_agenda(env)
    assert not coverage_path(env).exists()
    assert env.coordinator.agenda == []
    assert env.scheduler._in_flight is False


def test_runtime_attaches_on_creation_and_detaches_before_closing(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch)
    scheduler = env.scheduler
    assert scheduler._agenda_store is env.runtime.agenda_store
    assert scheduler._agenda_coverage_store is env.runtime.coverage_store
    assert scheduler.agenda_coverage_mode() == "on"
    seen = []
    real_close = env.runtime.coverage_store.close
    env.runtime.coverage_store.close = lambda: (
        seen.append(scheduler._agenda_store),
        real_close(),
    )
    env.runtime.stop()
    assert seen == [None]


def test_reply_only_runtime_never_replaces_or_detaches_the_recording_attachment(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch)
    temporary = AgendaRuntime(
        env.directory,
        coordinator=env.coordinator,
        session_id=str(env.directory),
        scheduler=env.scheduler,
    )
    assert env.scheduler._agenda_store is env.runtime.agenda_store
    temporary.stop()
    assert env.scheduler._agenda_store is env.runtime.agenda_store
    assert env.scheduler.agenda_coverage_mode() == "on"


def test_failed_summary_child_reports_coverage_unavailable(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch)
    env.scheduler._child_failed = True
    assert env.scheduler.agenda_coverage_mode() == "unavailable"


def test_third_failure_for_a_batch_marks_it_processed_and_counts_skipped(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch, ["not json"] * 3)
    add_lines(env, 2)
    for _ in range(3):
        assert run_agenda(env)
        env.clock.advance(60)
    cov = env.runtime.coverage_store.load()
    assert {"line_0", "line_1"} <= set(cov["processed_entry_ids"])
    assert cov["skipped"] == 2
    assert env.scheduler._child_failed is False


def test_oversized_line_is_skipped_and_counted(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1)])
    add_lines(env, 1)
    giant = _Line("line_big", "mic", words(2000), 5.0)
    env.scheduler._all_lines.insert(0, giant)
    assert run_agenda(env)
    cov = env.runtime.coverage_store.load()
    assert "line_big" in cov["processed_entry_ids"]
    assert cov["skipped"] == 1
    assert "r0w0" in agenda_prompts(env)[0]


def test_emitted_event_has_the_fixture_key_set(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1, 2, 3)])
    add_lines(env, 3)
    assert run_agenda(env)
    event = env.coordinator.agenda[-1]
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert set(event) == set(fixture)
    assert set(event["items"][0]) == set(fixture["items"][0])
    assert set(event["wrap_up"]) == set(fixture["wrap_up"])
    assert event["session_id"] == str(env.directory)
    assert pytest.approx(event["horizon_elapsed"]) == 20.0


def test_idle_polls_do_not_reread_the_sidecars(tmp_path, monkeypatch):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1)])
    add_lines(env, 2)
    assert run_agenda(env)
    env.clock.advance(120)
    loads = []
    real_load = env.runtime.coverage_store.load
    monkeypatch.setattr(
        env.runtime.coverage_store,
        "load",
        lambda: (loads.append(1), real_load())[1],
    )
    for _ in range(5):
        with env.scheduler._lock:
            assert env.scheduler._agenda_candidate() is None
    assert len(loads) == 1
    add_lines(env, 1)
    with env.scheduler._lock:
        assert env.scheduler._agenda_candidate() is not None


def test_agenda_edit_invalidates_idle_cache_without_reprocessing_lines(
    tmp_path, monkeypatch
):
    env = make_env(tmp_path, monkeypatch, [agenda_matches(1)])
    add_lines(env, 1)
    assert run_agenda(env)
    env.clock.advance(120)
    with env.scheduler._lock:
        assert env.scheduler._agenda_candidate() is None
        idle_key = env.scheduler._agenda_idle_key

    coverage_loads = []
    real_load = env.runtime.coverage_store.load
    monkeypatch.setattr(
        env.runtime.coverage_store,
        "load",
        lambda: (coverage_loads.append(1), real_load())[1],
    )
    store = env.runtime.agenda_store
    store.replace(
        {
            "items": [
                {"id": "a", "text": "Revised budget review", "priority": True},
                {"id": "b", "text": "Hiring plan", "priority": False},
            ]
        },
        store.load().revision,
    )

    with env.scheduler._lock:
        assert env.scheduler._agenda_candidate() is None
        assert env.scheduler._agenda_idle_key != idle_key
    assert len(coverage_loads) == 1
    assert len(agenda_prompts(env)) == 1
