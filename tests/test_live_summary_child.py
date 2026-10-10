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


def test_context_fits_a_full_rebuild() -> None:
    """A MAX_REBUILD_WORDS rebuild, stored state and output fit the child context."""
    from scarecrow.live_summary import MAX_REBUILD_WORDS
    from scarecrow.live_summary_child import CHILD_CONTEXT, CHILD_MAX_TOKENS

    rebuild_tokens = int(MAX_REBUILD_WORDS * 1.4)
    overhead = 2000  # stored state JSON and prompt template
    assert rebuild_tokens + overhead + CHILD_MAX_TOKENS <= CHILD_CONTEXT
