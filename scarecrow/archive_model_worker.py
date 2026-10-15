"""Owned local GGUF child, using the live-summary process and pipe transport."""

from __future__ import annotations

import os
import time
from pathlib import Path

from scarecrow.live_summary_child import SpawnedChild


def _archive_child(conn, _path, payload, context_size):  # pragma: no cover
    """Load only the qualified pinned local backend and serve bounded requests."""
    from scarecrow.summarizer.backends import SummaryJob, _GgufBackend

    os.nice(19)
    backend = None
    try:
        job = SummaryJob.from_payload(payload)
        backend = _GgufBackend(
            Path(job.selection.asset.path), context_size, job.generation
        )
        backend.load()
        conn.send(("ready",))
        while True:
            request = conn.recv()
            if not request or request[0] != "generate":
                return
            text, _ = backend.generate(request[1], request[2])
            if not isinstance(text, str) or len(text.encode()) > 262144:
                raise ValueError("archive_output_capacity")
            conn.send(("ok", text))
    except (EOFError, BrokenPipeError):
        pass
    except Exception:
        # Neither exception messages nor prompts belong on the event stream.
        conn.send(("error", "archive_model_failed"))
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
