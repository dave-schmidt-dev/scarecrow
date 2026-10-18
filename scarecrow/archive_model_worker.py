"""Owned local GGUF child, using the live-summary process and pipe transport."""

from __future__ import annotations

import os
import time
from pathlib import Path

from scarecrow.live_summary_child import SpawnedChild

# Codes the child may report; anything else becomes ``archive_model_failed``.
_CHILD_CODES = frozenset({"archive_output_capacity", "archive_output_truncated"})


def _child_code(exc):
    """Bound the failure the child reports without its message or prompt text."""
    reason = exc.args[0] if exc.args and isinstance(exc.args[0], str) else ""
    if type(exc) is ValueError and reason in _CHILD_CODES:
        return reason
    # llama.cpp names an oversized prompt only in its message.
    if type(exc) is ValueError and "context window" in reason:
        return "archive_context_overflow"
    return "archive_model_failed"


def _archive_child(conn, _path, payload, context_size):
    """Load only the qualified pinned local backend and serve bounded requests.

    A request carrying a schema is a contracted report or title: it returns the
    model's raw JSON under a grammar. Other requests keep the summary cleanup.
    """
    from scarecrow.summarizer.backends import SummaryJob, _GgufBackend

    os.nice(19)
    backend = None
    try:
        job = SummaryJob.from_payload(payload)
        backend = _GgufBackend(
            Path(job.selection.asset.path), context_size, job.generation
        )
        try:
            backend.load()
        except Exception:
            loaded = False
        else:
            loaded = True
            conn.send(("ready",))
        while True:
            request = conn.recv()
            if not request or request[0] != "generate":
                return
            if not loaded:
                # Answer the pending request; closing first breaks the parent's send.
                conn.send(("error", "archive_model_load_failed"))
                return
            options = request[3] if len(request) > 3 else None
            if isinstance(options, dict) and options.get("schema") is not None:
                text = backend.complete_json(
                    request[1], request[2], options["schema"], options["max_tokens"]
                )
            else:
                text, _ = backend.generate(request[1], request[2])
            if not isinstance(text, str) or len(text.encode()) > 262144:
                raise ValueError("archive_output_capacity")
            conn.send(("ok", text))
    except (EOFError, BrokenPipeError):
        pass
    except Exception as exc:
        # Neither exception messages nor prompts belong on the event stream.
        conn.send(("error", _child_code(exc)))
    finally:
        if backend is not None:
            backend.close()
        conn.close()


def create_archive_child(job, context_size):
    """Allocate a supervised child only after the existing owner grants its lane."""
    return SpawnedChild(
        job.selection.asset.path,
        target=_archive_child,
        target_args=(job.to_payload(), context_size),
    )


def drain_child(child, deadline):
    """Return acknowledged termination, never treating a timeout as release."""
    return child.terminate_and_reap(max(0.0, deadline - time.monotonic()))
