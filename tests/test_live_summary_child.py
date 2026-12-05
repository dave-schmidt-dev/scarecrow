"""Parent-side protocol tests for the live summary GGUF child."""

from __future__ import annotations

import logging
import multiprocessing
import os
import signal

import pytest

from scarecrow.live_summary_child import SpawnedChild


def _group_fixture(conn, _path):
    conn.send(("ready",))
    while True:
        try:
            message = conn.recv()
        except (EOFError, OSError):
            return
        if not message or message[0] != "generate":
            return
        conn.send(("ok", "synthetic"))


def _handle_with_pipe() -> tuple[SpawnedChild, object]:
    parent, child = multiprocessing.Pipe()
    handle = SpawnedChild.__new__(SpawnedChild)
    handle._conn = parent
    return handle, child


def test_first_generate_consumes_ready_message() -> None:
    """Regression: the load-time ("ready",) message must not break the first answer."""
    handle, child = _handle_with_pipe()
    child.send(("ready",))
    child.send(("ok", "## Overview\nfirst"))
    assert handle.generate("system", "user", timeout=1.0) == "## Overview\nfirst"
    assert child.recv() == ("generate", "system", "user")
    child.send(("ok", "second"))
    assert handle.generate("system", "user", timeout=1.0) == "second"


def test_owned_process_group_can_pause_and_reap_model_children():
    child = SpawnedChild("synthetic.gguf", target=_group_fixture)
    try:
        assert child.generate("system", "user", timeout=2) == "synthetic"
        assert os.getpgid(child.pid) == child.pid
        child.signal(signal.SIGSTOP)
        child.signal(signal.SIGCONT)
    finally:
        assert child.terminate_and_reap(2)


def test_qwen_live_child_uses_schema_api_and_nonthinking_sampling(
    tmp_path, monkeypatch
):
    from scarecrow import live_summary_child
    from scarecrow.live_summary_requests import output_schema
    from scarecrow.summarizer import llama_server_backend
    from tests.test_component_assets import gguf_bytes

    model_path = tmp_path / "qwen4.gguf"
    model_path.write_bytes(gguf_bytes(architecture="qwen4"))

    class FakeServer:
        def __init__(self, path, context):
            assert path == str(model_path)
            assert context == live_summary_child.CHILD_CONTEXT
            self.calls = []
            self.closed = False
            instances.append(self)

        def load(self):
            return None

        def create_chat_completion(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 2},
            }

        def close(self):
            self.closed = True

    class FakeConn:
        def __init__(self):
            self.messages = [
                (
                    "generate",
                    "synthetic system",
                    "synthetic user",
                    {
                        "schema": output_schema(),
                        "max_tokens": 11,
                    },
                )
            ]
            self.sent = []

        def send(self, message):
            self.sent.append(message)

        def recv(self):
            if self.messages:
                return self.messages.pop(0)
            raise EOFError

    instances = []
    monkeypatch.setattr(live_summary_child.os, "nice", lambda _value: None)
    monkeypatch.setattr(llama_server_backend, "LlamaServerBackend", FakeServer)
    conn = FakeConn()
    live_summary_child._child_main(conn, str(model_path))

    call = instances[0].calls[0]
    assert instances[0].closed
    assert conn.sent[0] == ("ready",)
    assert conn.sent[1][0:2] == ("ok", "{}")
    assert call["response_format"] == {
        "type": "json_object",
        "schema": output_schema(),
    }
    assert call["max_tokens"] == 11
    assert {
        key: call[key]
        for key in (
            "temperature",
            "top_p",
            "top_k",
            "min_p",
            "presence_penalty",
            "repeat_penalty",
        )
    } == {
        "temperature": 0.7,
        "top_p": 0.80,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 1.5,
        "repeat_penalty": 1.0,
    }


def test_load_error_surfaces_as_runtime_error() -> None:
    handle, child = _handle_with_pipe()
    child.send(("error", "ValueError: bad gguf"))
    with pytest.raises(RuntimeError, match="bad gguf"):
        handle.generate("system", "user", timeout=1.0)


def test_ready_without_answer_times_out() -> None:
    handle, child = _handle_with_pipe()
    child.send(("ready",))
    with pytest.raises(TimeoutError):
        handle.generate("system", "user", timeout=0.2)


def test_byte_budgets_fit_child_context_without_full_history_rebuild() -> None:
    """UTF8 byte caps conservatively cover tokens, even for multibyte input."""
    from scarecrow.live_summary_child import CHILD_CONTEXT, CHILD_MAX_TOKENS
    from scarecrow.live_summary_requests import CONTEXT_BYTES, INPUT_BYTES, NOTE_BYTES

    prompt_overhead = 2048
    assert (
        INPUT_BYTES + CONTEXT_BYTES + NOTE_BYTES + prompt_overhead + CHILD_MAX_TOKENS
        <= CHILD_CONTEXT
    )


def test_metadata_reply_keeps_generate_string_compatibility() -> None:
    handle, child = _handle_with_pipe()
    child.send(("ready",))
    child.send(
        (
            "ok",
            "synthetic output",
            {
                "finish_reason": "length",
                "completion_tokens": 2048,
                "unexpected": "do not retain",
            },
        )
    )
    ready = []
    handle.on_ready = lambda: ready.append(True)
    assert handle.generate("system", "user", timeout=1) == "synthetic output"
    assert ready == [True]
    assert handle.last_completion_metadata == {
        "finish_reason": "length",
        "completion_tokens": 2048,
        "output_length": len("synthetic output"),
    }
    child.send(("ok", "legacy output"))
    assert handle.generate("system", "user", timeout=1) == "legacy output"
    assert ready == [True, True]
    assert handle.last_completion_metadata == {"output_length": len("legacy output")}


def test_bounded_request_carries_explicit_grammar_and_caps():
    from scarecrow.live_summary_requests import Request, output_schema

    handle, child = _handle_with_pipe()
    child.send(("ok", "{}"))
    request = Request("system", "user", output_schema())
    assert handle.generate_request(request, timeout=1) == "{}"
    sent = child.recv()
    assert sent[:3] == ("generate", "system", "user")
    assert sent[3] == {"schema": output_schema(), "max_tokens": 2048}


def test_grammar_failure_is_structural_and_never_unconstrained_fallback():
    from scarecrow.live_summary_requests import StructuralError

    handle, child = _handle_with_pipe()
    child.send(("structural", "grammar construction failed"))
    with pytest.raises(StructuralError):
        handle.generate("system", "user", timeout=1)


def test_deadline_excludes_suspension_wall_time():
    import threading
    import time

    handle, child = _handle_with_pipe()
    # Active time is frozen while admission suspends the child.
    active = [0.0]

    def answer_later():
        time.sleep(0.15)
        child.send(("ok", "resumed"))

    sender = threading.Thread(target=answer_later)
    sender.start()
    assert (
        handle._exchange(
            ("generate", "s", "u"), timeout=0.05, active_clock=lambda: active[0]
        )
        == "resumed"
    )
    sender.join(1)


def test_format_request_carries_exact_grammar_without_unconstrained_fallback():
    from scarecrow.live_summary_requests import Request
    from scarecrow.live_transcript_format import exact_grammar

    handle, child = _handle_with_pipe()
    child.send(("ok", '{"text":"Hello."}'))
    request = Request(
        "punctuate",
        "hello",
        {},
        max_tokens=1024,
        kind="format",
        grammar=exact_grammar("hello"),
    )
    assert handle.generate_request(request, timeout=1) == '{"text":"Hello."}'
    sent = child.recv()
    assert sent[3] == {
        "schema": {},
        "max_tokens": 1024,
        "kind": "format",
        "grammar": exact_grammar("hello"),
    }
    child.send(("structural", "exact grammar failed"))
    from scarecrow.live_summary_requests import StructuralError

    with pytest.raises(StructuralError):
        handle.generate_request(request, timeout=1)


class _NotePassFailsChild:
    """Pass A answers (rejected, as in production); the note pass raises."""

    pid = 43210

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.closed = False

    def generate(self, system_prompt, user_content, *, timeout=None):
        from scarecrow.live_summary_sections import PASS_B_SYSTEM

        if self.closed:
            raise EOFError("child killed")
        if system_prompt == PASS_B_SYSTEM:
            raise self.error
        return "broken"

    def close(self) -> None:
        self.closed = True


def _live_session(tmp_path, error=None):
    from tests.test_live_summary import note_event, sections
    from tests.test_live_summary_activity import bound

    scheduler, clock, _, _, events = bound(tmp_path)
    spawned = []

    def spawn(_):
        spawned.append(_NotePassFailsChild(error or TimeoutError("late")))
        return spawned[-1]

    scheduler._spawn_fn = spawn
    scheduler._stored_state = sections("Kept history")
    scheduler._annotation_events = [note_event("Follow up", "a")]
    return scheduler, clock, events, spawned


def _live_cycle(scheduler, clock, index, seconds=40.0):
    """One refresh after a new transcript line, as during a call in progress."""
    from scarecrow.live_summary_sections import _Line

    line = _Line(f"line_{index}", "mic", f"words {index}", index)
    scheduler._pending_lines.append(line)
    scheduler._entries.append((line.entry_id, "mic"))
    clock.advance(seconds)
    scheduler._refresh_once(scheduler._generation)


def _drop_messages(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "Live summary child dropped" in record.getMessage()
    ]


def test_alternating_success_and_timeout_stops_reloading_the_child(tmp_path, caplog):
    """Regression: pass A's transport success reset the budget a later note pass
    spent, so every refresh silently killed and reloaded the model all call."""
    caplog.set_level(logging.WARNING)
    scheduler, clock, events, spawned = _live_session(tmp_path)
    for index in range(12):
        _live_cycle(scheduler, clock, index)
    assert len(spawned) == 3
    from scarecrow.live_summary_lifecycle import WARNING_CHILD_UNSTABLE

    assert all(child.closed for child in spawned)
    drops = _drop_messages(caplog)
    assert len(drops) == len(spawned)
    for message in drops:
        assert "reason=exchange_failed" in message
        assert "request=annotation" in message
        assert "error=TimeoutError" in message
    assert "respawn=stopped" in drops[-1]
    assert "late" not in caplog.text
    assert WARNING_CHILD_UNSTABLE in scheduler._warnings
    published = [event for event in events if "sections" in event]
    assert WARNING_CHILD_UNSTABLE in published[-1]["warnings"]
    assert published[-1]["sections"]["overview"] == "Kept history"
    assert scheduler._stored_state["overview"] == "Kept history"
    assert scheduler._child is None and scheduler._child_handle() is None
    assert len(spawned) == 3


def test_one_kinds_success_never_resets_another_kinds_transport_budget(tmp_path):
    from scarecrow.live_summary_requests import MAX_TRANSPORT_ATTEMPTS

    scheduler, clock, _, spawned = _live_session(
        tmp_path, RuntimeError("live summary child failed")
    )
    # Drops 11 minutes apart never trip the session guard (3 within 10 minutes),
    # so only the note pass's own transport budget can stop the reloads.
    for index in range(12):
        _live_cycle(scheduler, clock, index, 11 * 60.0)
    assert len(spawned) == MAX_TRANSPORT_ATTEMPTS
    from scarecrow.live_summary_lifecycle import (
        CHILD_DROP_WINDOW_SECONDS,
        WARNING_CHILD_UNSTABLE,
    )

    assert CHILD_DROP_WINDOW_SECONDS < 11 * 60.0
    assert scheduler._child_failed
    assert WARNING_CHILD_UNSTABLE not in scheduler._warnings
    assert scheduler._transport_failures.get("annotation") == MAX_TRANSPORT_ATTEMPTS
    assert not scheduler._transport_failures.get("summary")


def test_every_drop_logs_a_reason_and_a_new_session_resets_the_guard(tmp_path, caplog):
    import signal

    from scarecrow.live_summary_lifecycle import (
        CHILD_DROP_WINDOW_SECONDS,
        WARNING_CHILD_UNSTABLE,
    )
    from tests.test_live_summary import FakeChild
    from tests.test_live_summary_activity import bound

    caplog.set_level(logging.WARNING)
    scheduler, clock, _, _, _ = bound(tmp_path)
    spawned = []
    scheduler._spawn_fn = lambda _: spawned.append(FakeChild()) or spawned[-1]

    def refuse_sigcont(pid, sig):
        if sig == signal.SIGCONT:
            raise ProcessLookupError(pid)

    scheduler._signal_fn = refuse_sigcont

    def drop_stopped_child(*, in_flight: bool) -> None:
        assert scheduler._child_handle() is not None
        scheduler._child_stopped, scheduler._stopped_since = True, clock()
        scheduler._in_flight = in_flight
        if in_flight:
            clock.advance(scheduler._suspend_limit + 1)
        scheduler._poll_admission()
        assert scheduler._child is None
        # The finished job clears its abandonment, as _execute_refresh does.
        scheduler._generation += 1
        scheduler._in_flight = scheduler._abandoned_current = False

    drop_stopped_child(in_flight=False)
    clock.advance(CHILD_DROP_WINDOW_SECONDS + 1)
    drop_stopped_child(in_flight=True)
    drop_stopped_child(in_flight=False)
    assert WARNING_CHILD_UNSTABLE not in scheduler._warnings
    drop_stopped_child(in_flight=False)
    drops = _drop_messages(caplog)
    assert [message.split("reason=")[1].split()[0] for message in drops] == [
        "resume_failed",
        "suspend_abandoned",
        "resume_failed",
        "resume_failed",
    ]
    assert [message.split("recent_drops=")[1].split()[0] for message in drops] == [
        "1",
        "1",
        "2",
        "3",
    ]
    assert WARNING_CHILD_UNSTABLE in scheduler._warnings
    assert scheduler._child_handle() is None and len(spawned) == 4

    next_session = tmp_path / "next"
    next_session.mkdir()
    scheduler._poll_interval = 3600.0
    scheduler.begin(next_session)
    try:
        assert WARNING_CHILD_UNSTABLE not in scheduler._warnings
        assert not scheduler._child_failed
        assert scheduler._child_handle() is spawned[-1] and len(spawned) == 5
    finally:
        scheduler.end()
