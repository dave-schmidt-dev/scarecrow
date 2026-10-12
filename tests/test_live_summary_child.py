"""Parent-side protocol tests for the live summary GGUF child."""

from __future__ import annotations

import multiprocessing

import pytest

from scarecrow.live_summary_child import SpawnedChild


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
