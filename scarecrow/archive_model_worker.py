"""Owned local GGUF child, using the live-summary process and pipe transport."""

from __future__ import annotations

import contextlib
import logging
import os
import time
from pathlib import Path

from scarecrow.live_summary_child import SpawnedChild

log = logging.getLogger(__name__)

# Per-call bound for owner summary generation. Observed post-stop summaries,
# model load included, finished within 35 s; 300 s is the archive job ceiling.
SUMMARY_CALL_TIMEOUT = 120.0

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


def _request_binding(options):
    """Rebind the parent's exact-call journal so the child records each completion."""
    binding = options.get("journal") if isinstance(options, dict) else None
    if binding is None:
        return contextlib.nullcontext()
    from scarecrow.summarizer.requests import RequestJournal, bind_request_journal

    return bind_request_journal(
        RequestJournal(Path(binding["path"])), binding["identity"], binding["phase"]
    )


def _archive_child(conn, _path, payload, context_size):
    """Load only the qualified pinned local backend and serve bounded requests.

    A request carrying a schema is a contracted report or title: it returns the
    model's raw JSON under a grammar. Other requests keep the summary cleanup,
    journaled into the parent's request journal when the request names it.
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
            if isinstance(options, dict) and options.get("preflight"):
                supported = backend.prepare_json(options["schema"])
                conn.send(("ok", "supported" if supported else "unsupported"))
                continue
            if isinstance(options, dict) and options.get("schema") is not None:
                with _request_binding(options):
                    text = backend.complete_json(
                        request[1], request[2], options["schema"], options["max_tokens"]
                    )
            else:
                with _request_binding(options):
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


class ChildGgufBackend:
    """Owner summary backend whose pinned model runs in a killable child.

    llama.cpp cannot be cancelled in-thread, so every ``generate`` is bounded by
    ``timeout`` (the first also covers the model load) and a timeout terminates
    and reaps the child before the caller records the failure. Asset and receipt
    validation stay with the parent; the child writes its exact completion
    records into the parent's bound request journal.
    """

    def __init__(
        self,
        job,
        ctx_size,
        *,
        timeout=SUMMARY_CALL_TIMEOUT,
        child_factory=create_archive_child,
    ):
        if type(timeout) not in (int, float) or not 0 < timeout <= 300:
            raise ValueError("summary_timeout_bounds")
        self._job = job
        self._ctx_size = ctx_size
        self._timeout = timeout
        self._child_factory = child_factory
        self._child = None

    def load(self):
        """Start the child; it loads the model and announces ready on its own."""
        self._child = self._child_factory(self._job, self._ctx_size)

    def generate(self, system_prompt, user_content):
        """Return ``(text, 0)`` from one bounded child call."""
        from scarecrow.summarizer.requests import current_request_binding

        if self._child is None:
            raise RuntimeError("summary_child_not_loaded")
        options = {"schema": None, "journal": current_request_binding()}
        try:
            text = self._child.generate(
                system_prompt,
                user_content,
                timeout=self._call_timeout(),
                options=options,
            )
        except TimeoutError:
            log.warning("Summary model timed out after %.0f s", self._timeout)
            # Reap first so no late child record lands after the caller's failure.
            self.close()
            raise
        return text, 0

    def close(self):
        """Terminate and reap the child; idempotent."""
        child, self._child = self._child, None
        if child is not None and not child.terminate_and_reap(5.0):
            log.warning("Summary model child did not exit within 5 s")

    def complete_json(self, system_prompt, user_content, schema, max_tokens):
        """Run one journal-bound structured request with the same child deadline."""
        from scarecrow.summarizer.requests import current_request_binding

        if self._child is None:
            raise RuntimeError("summary_child_not_loaded")
        options = {
            "schema": schema,
            "max_tokens": max_tokens,
            "journal": current_request_binding(),
        }
        try:
            return self._child.generate(
                system_prompt,
                user_content,
                timeout=self._call_timeout(),
                options=options,
            )
        except TimeoutError:
            self.close()
            raise

    def prepare_json(self, schema):
        """Probe grammar capability in the existing loaded child without inference."""
        if self._child is None:
            raise RuntimeError("summary_child_not_loaded")
        self._preflight_deadline = time.monotonic() + self._timeout
        try:
            return (
                self._child.generate(
                    "",
                    "",
                    timeout=self._timeout,
                    options={"preflight": True, "schema": schema},
                )
                == "supported"
            )
        except TimeoutError:
            self.close()
            raise

    def _call_timeout(self):
        """Grammar preflight and first completion share the original call bound."""
        deadline = getattr(self, "_preflight_deadline", None)
        self._preflight_deadline = None
        if deadline is None:
            return self._timeout
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("summary grammar preparation exhausted call deadline")
        return remaining
