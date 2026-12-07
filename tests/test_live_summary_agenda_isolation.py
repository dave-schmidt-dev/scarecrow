"""Failure isolation tests for kind='agenda' and transcript line durations."""

from __future__ import annotations

import json
import logging
import signal
from types import SimpleNamespace

import pytest

from scarecrow.live_summary_lifecycle import (
    CHILD_DROP_WINDOW_SECONDS,
    WARNING_CHILD_UNSTABLE,
)
from scarecrow.live_summary_requests import (
    MAX_TRANSPORT_ATTEMPTS,
    Request,
    StructuralError,
)
from scarecrow.live_summary_sections import _build_pass_a_prompt, _Line
from scarecrow.live_transcript_projection import project_document
from tests.test_live_summary import FakeChild, batch
from tests.test_live_summary_activity import bound
from tests.test_live_summary_annotations import output as annotation_output


class _ScriptedChild:
    """Synthetic child supporting generate_request for agenda/summary/annotation."""

    pid = 54321

    def __init__(
        self,
        *,
        structural_kinds: set[str] | None = None,
        transport_error: BaseException | None = None,
    ) -> None:
        self.structural_kinds = set(structural_kinds or ())
        self.transport_error = transport_error
        self.requests: list[Request] = []
        self.closed = False
        self.last_completion_metadata: dict[str, object] = {}

    def generate_request(self, request: Request, *, timeout: float, active_clock):
        if self.closed:
            raise EOFError("child killed")
        assert timeout > 0
        assert active_clock() >= 0.0
        self.requests.append(request)
        if request.kind in self.structural_kinds:
            raise StructuralError(f"structural failure for {request.kind}")
        if self.transport_error is not None:
            raise self.transport_error
        if request.kind == "agenda":
            return json.dumps({"matches": [{"item": 1, "lines": [1]}]})
        if request.kind == "annotation":
            return annotation_output("Follow up.", "action_items")
        return json.dumps(batch(f"Summary {len(self.requests)}."))

    def close(self) -> None:
        self.closed = True


def _agenda_request(*, grammar: str | None = None) -> Request:
    return Request(
        system="Agenda system",
        prompt="Agenda prompt",
        schema={"type": "object", "properties": {"matches": {"type": "array"}}},
        max_tokens=512,
        kind="agenda",
        grammar=grammar,
    )


def _pend(scheduler, entry_id: str, text: str) -> None:
    line = _Line(entry_id, "mic", text, float(len(scheduler._all_lines)))
    scheduler._all_lines.append(line)
    scheduler._entries.append((entry_id, "mic"))
    scheduler._pending_lines.append(line)
    scheduler._pending_words += len(text.split())


def test_agenda_exchange_uses_ordinary_schema_path_without_grammar(tmp_path):
    child = _ScriptedChild()
    scheduler, _, _, _, _ = bound(tmp_path)
    scheduler._spawn_fn = lambda _: child

    raw, outcome, used_child = scheduler._exchange(
        _agenda_request(grammar=None), scheduler._generation
    )
    assert outcome == "content"
    assert used_child is child
    assert json.loads(raw) == {"matches": [{"item": 1, "lines": [1]}]}
    assert child.requests[0].kind == "agenda"
    assert child.requests[0].grammar is None

    # Format requests still enforce the exact-token grammar check.
    format_req = Request("sys", "hello", {}, kind="format", grammar=None)
    raw_fmt, outcome_fmt, _ = scheduler._exchange(format_req, scheduler._generation)
    assert raw_fmt is None
    assert outcome_fmt == "structural"
    assert scheduler._format_unavailable is True


def test_three_agenda_transport_failures_isolate_summaries_and_backoff(tmp_path):
    scheduler, clock, _, _, _ = bound(tmp_path)
    spawned: list[_ScriptedChild] = []

    def spawn(_):
        if len(spawned) < MAX_TRANSPORT_ATTEMPTS:
            child = _ScriptedChild(transport_error=EOFError("gone"))
        else:
            child = _ScriptedChild()
        spawned.append(child)
        return child

    scheduler._spawn_fn = spawn
    clock.advance(5.0)
    for attempt in range(MAX_TRANSPORT_ATTEMPTS):
        raw, outcome, _ = scheduler._exchange(_agenda_request(), scheduler._generation)
        assert raw is None
        expected_outcome = (
            "structural" if attempt + 1 == MAX_TRANSPORT_ATTEMPTS else "deferred"
        )
        assert outcome == expected_outcome

    assert scheduler._agenda_unavailable is True
    assert scheduler._child_failed is False
    assert WARNING_CHILD_UNSTABLE not in scheduler._warnings
    assert scheduler._next_allowed == 0.0
    # Only the agenda kind backs off, by one second from the failure time.
    assert scheduler._agenda_next == pytest.approx(scheduler._clock() + 1.0)
    assert scheduler._child_handle("agenda") is None
    assert all(c.closed for c in spawned)

    # A subsequent summary request still spawns the fake child and succeeds.
    _pend(scheduler, "line_0", "We agreed on the release date.")
    scheduler._refresh_once(scheduler._generation)
    assert len(spawned) == MAX_TRANSPORT_ATTEMPTS + 1
    assert scheduler._child is spawned[-1]
    assert not spawned[-1].closed
    assert scheduler._stored_state is not None
    assert scheduler._stored_state["overview"].startswith("Summary")
    assert scheduler._child_failed is False


def test_agenda_structural_error_keeps_child_and_summary_kinds_available(tmp_path):
    child = _ScriptedChild(structural_kinds={"agenda"})
    scheduler, _, _, _, _ = bound(tmp_path)
    scheduler._spawn_fn = lambda _: child

    raw, outcome, used_child = scheduler._exchange(
        _agenda_request(), scheduler._generation
    )
    assert raw is None
    assert outcome == "structural"
    assert used_child is child
    assert scheduler._agenda_unavailable is True
    assert "agenda" not in scheduler._unavailable_kinds
    assert not scheduler._warnings
    assert not child.closed and scheduler._child is child
    assert scheduler._child_handle("agenda") is None

    for kind in ("summary", "annotation", "context_rebase"):
        assert scheduler._child_handle(kind) is child

    _pend(scheduler, "line_0", "We finalized the budget.")
    scheduler._refresh_once(scheduler._generation)
    assert scheduler._stored_state["overview"].startswith("Summary")
    assert [req.kind for req in child.requests] == ["agenda", "summary"]


def test_three_agenda_suspend_abandons_isolate_summaries_and_reset_clears(tmp_path):
    scheduler, clock, transcriber, signals, _ = bound(tmp_path)
    spawned: list[FakeChild] = []
    scheduler._spawn_fn = lambda _: spawned.append(FakeChild()) or spawned[-1]

    for index in range(3):
        child = scheduler._child_handle("summary")
        assert child is not None
        scheduler._job_kind = "agenda"
        scheduler._in_flight = True
        scheduler._child_stopped = True
        scheduler._stopped_since = clock()
        # Space drops beyond CHILD_DROP_WINDOW_SECONDS; agenda still disables on 3rd.
        clock.advance(CHILD_DROP_WINDOW_SECONDS + scheduler._suspend_limit + 1.0)
        transcriber.pending = 1
        scheduler._poll_admission()
        assert scheduler._child is None
        assert child.closed
        assert (child.pid, signal.SIGKILL) in signals
        scheduler._in_flight = False
        scheduler._abandoned_current = False
        scheduler._job_kind = None
        scheduler._generation += 1
        transcriber.pending = 0
        if index < 2:
            assert scheduler._agenda_unavailable is False

    assert scheduler._agenda_unavailable is True
    assert len(scheduler._agenda_drops) == 3
    assert scheduler._child_drops == type(scheduler._child_drops)()
    assert scheduler._child_failed is False
    assert WARNING_CHILD_UNSTABLE not in scheduler._warnings
    assert scheduler._child_handle("agenda") is None

    # A summary request spawns a fresh child and completes.
    scheduler._spawn_fn = lambda _: spawned.append(_ScriptedChild()) or spawned[-1]
    _pend(scheduler, "line_0", "Action item assigned to engineering.")
    scheduler._refresh_once(scheduler._generation)
    assert len(spawned) == 4
    assert scheduler._child is spawned[-1]
    assert scheduler._stored_state["overview"].startswith("Summary")

    # _reset_lifecycle clears agenda drop tracking and availability.
    scheduler._reset_lifecycle()
    assert scheduler._agenda_drops == []
    assert scheduler._agenda_unavailable is False
    assert scheduler._agenda_next == 0.0


def test_three_agenda_resume_failures_set_agenda_unavailable_only(tmp_path):
    scheduler, clock, transcriber, _, _ = bound(tmp_path)
    spawned: list[FakeChild] = []
    scheduler._spawn_fn = lambda _: spawned.append(FakeChild()) or spawned[-1]
    scheduler._signal_fn = lambda _pid, sig: (
        (_ for _ in ()).throw(ProcessLookupError("gone"))
        if sig == signal.SIGCONT
        else None
    )

    for _ in range(3):
        child = scheduler._child_handle("agenda")
        assert child is not None
        scheduler._job_kind = "agenda"
        scheduler._in_flight = True
        scheduler._child_stopped = True
        scheduler._stopped_since = clock()
        transcriber.pending = 0
        scheduler._poll_admission()
        assert scheduler._child is None
        assert child.closed
        scheduler._in_flight = False
        scheduler._job_kind = None
        clock.advance(1.0)

    assert scheduler._agenda_unavailable is True
    assert scheduler._child_failed is False
    assert WARNING_CHILD_UNSTABLE not in scheduler._warnings
    assert scheduler._child_handle("agenda") is None
    assert scheduler._child_handle("summary") is not None


def test_three_summary_drops_still_set_child_failed(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    scheduler, clock, transcriber, _, _ = bound(tmp_path)
    spawned: list[FakeChild] = []
    scheduler._spawn_fn = lambda _: spawned.append(FakeChild()) or spawned[-1]

    for _ in range(3):
        assert scheduler._child_handle("summary") is not None
        scheduler._job_kind = "summary"
        scheduler._in_flight = True
        scheduler._child_stopped = True
        scheduler._stopped_since = clock()
        clock.advance(scheduler._suspend_limit + 1.0)
        transcriber.pending = 1
        scheduler._poll_admission()
        scheduler._in_flight = False
        scheduler._abandoned_current = False
        scheduler._job_kind = None
        scheduler._generation += 1

    assert scheduler._child_failed is True
    assert WARNING_CHILD_UNSTABLE in scheduler._warnings
    assert scheduler._child_handle("summary") is None
    assert len(scheduler._child_drops) == 3


def _doc_entry(entry_id: str, text: str, words=None, elapsed: float = 10.0):
    return SimpleNamespace(
        entry_id=entry_id,
        source="mic",
        entry_type="transcript",
        text=text,
        elapsed=elapsed,
        words=words,
        is_deleted=False,
    )


def test_project_document_line_durations_for_split_unsplit_and_no_words():
    split_words = ((0.5, 1.25, "one"), (1.5, 2.0, "two"), (2.25, 3.75, "three"))
    unsplit_words = ((0.2, 0.8, "alpha"), (1.0, 2.7, "beta"))
    entries = [
        _doc_entry("line_0", "one two three", words=split_words),
        _doc_entry("line_1", "alpha beta", words=unsplit_words),
        _doc_entry("line_2", "no timings", words=None),
        _doc_entry("line_3", "invalid split fallback", words=((0.1, 0.9, "only"),)),
    ]
    ops = [
        {"op": "split", "entry_id": "line_0", "at_words": [1]},
        {"op": "split", "entry_id": "line_3", "at_words": [5]},
    ]
    doc = SimpleNamespace(
        entries=entries, has_conflict=False, correction_state_available=True
    )
    projection = project_document(doc, ops)

    assert [line.entry_id for line in projection.lines] == [
        "line_0~1",
        "line_0~2",
        "line_1",
        "line_2",
        "line_3",
    ]
    assert projection.lines[0].duration == pytest.approx(0.75)  # 1.25 - 0.5
    assert projection.lines[1].duration == pytest.approx(2.25)  # 3.75 - 1.5
    assert projection.lines[2].duration == pytest.approx(2.5)  # 2.7 - 0.2
    assert projection.lines[3].duration == 0.0
    assert projection.lines[4].duration == pytest.approx(0.8)  # 0.9 - 0.1


def test_read_transcript_sets_line_duration_and_preserves_pass_a_prompt(tmp_path):
    scheduler, _, _, _, _ = bound(tmp_path)
    events = [
        {
            "type": "transcript",
            "source": "mic",
            "elapsed": 12.0,
            "text": "hello world",
            "words": [[0.25, 0.75, "hello"], [0.8, 1.95, "world"]],
        },
        {
            "type": "transcript",
            "source": "sys",
            "elapsed": 15.0,
            "text": "plain line",
        },
    ]
    (tmp_path / "transcript.jsonl").write_text(
        "\n".join(json.dumps(event) for event in events) + "\n",
        encoding="utf-8",
    )

    scheduler._read_transcript()
    assert len(scheduler._all_lines) == 2
    assert scheduler._all_lines[0].duration == pytest.approx(1.7)
    assert scheduler._all_lines[1].duration == 0.0

    # Summary prompt rendering is unchanged by _Line.duration.
    prompt_with_dur = _build_pass_a_prompt(None, scheduler._all_lines, {})
    prompt_zero_dur = _build_pass_a_prompt(
        None,
        [
            _Line("line_0", "mic", "hello world", 12.0),
            _Line("line_1", "sys", "plain line", 15.0),
        ],
        {},
    )
    assert prompt_with_dur == prompt_zero_dur
