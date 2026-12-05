"""Low-priority GGUF generation child for the live summary.

Spawned once per recording by :class:`scarecrow.live_summary.LiveSummaryScheduler`,
which suspends it with SIGSTOP whenever STT or speaker detection is busy. Small
batches keep at most one short GPU batch in flight when it stops.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import multiprocessing
import os
import signal
import threading
import time
import warnings
from pathlib import Path

log = logging.getLogger(__name__)

CHILD_THREADS = 2
CHILD_BATCH = 64
CHILD_UBATCH = 64
# Finite byte-budgeted input, context and output fit even without token estimates.
CHILD_CONTEXT = 16384
CHILD_MAX_TOKENS = 2048


def completion_metadata(response: object) -> dict[str, object]:
    """Allowlist completion diagnostics, excluding prompts and generated text."""
    if not isinstance(response, dict):
        return {}
    choices = response.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else {}
    if not isinstance(choice, dict):
        choice = {}
    reason = choice.get("finish_reason")
    metadata: dict[str, object] = {
        "finish_reason": reason
        if isinstance(reason, str)
        and reason in {"stop", "length", "content_filter", "tool_calls"}
        else "unknown"
    }
    usage = response.get("usage")
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = usage.get(key) if isinstance(usage, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            metadata[key] = min(value, 2147483647)
    return metadata


@functools.cache
def _warn_precheck_unavailable() -> None:
    """Warn once per process that the grammar precheck is being skipped."""
    log.warning(
        "llama-cpp-python lacks the private attributes the grammar precheck "
        "reads; skipping it, so a grammar llama.cpp rejects may crash the child"
    )


def grammar_accepted(lib, model, grammar) -> bool:
    """Return False when llama.cpp rejects ``grammar`` for ``model``'s vocab.

    llama-cpp-python builds a GBNF string without parsing it; llama.cpp parses it
    only at generation, and a rejected grammar yields a NULL sampler that crashes
    ``create_chat_completion``. This makes the same native call first and frees
    the sampler. Missing private attributes skip the check (returns True) and
    log one WARNING per process.

    Args:
        lib: The ``llama_cpp`` module (or a fake exposing the same two calls).
        model: A loaded ``llama_cpp.Llama``; a vocab-only load is enough.
        grammar: A ``llama_cpp.LlamaGrammar``.
    """
    try:
        vocab = model._model.vocab
        text = grammar._grammar.encode("utf-8")
        root = grammar._root.encode("utf-8")
        init, free = lib.llama_sampler_init_grammar, lib.llama_sampler_free
    except AttributeError:
        _warn_precheck_unavailable()
        return True
    sampler = init(vocab, text, root)
    if not sampler:
        return False
    free(sampler)
    return True


def _child_main(conn, gguf_path: str) -> None:  # pragma: no cover - spawn child
    """Load the GGUF once and serve ``("generate", system, user)`` requests."""
    os.nice(19)
    warnings.filterwarnings("ignore")
    server_runtime = False
    try:
        from scarecrow.components.assets import inspect_gguf_metadata
        from scarecrow.components.gguf_metadata import QWEN4_ARCHITECTURES

        try:
            metadata = inspect_gguf_metadata(Path(gguf_path))
        except (OSError, ValueError):
            metadata = None
        if metadata is not None and metadata.architecture in QWEN4_ARCHITECTURES:
            from scarecrow.summarizer.llama_server_backend import LlamaServerBackend

            model = LlamaServerBackend(gguf_path, CHILD_CONTEXT)
            model.load()
            server_runtime = True
        else:
            import llama_cpp
            from llama_cpp import Llama, LlamaGrammar

            model = Llama(
                model_path=gguf_path,
                n_ctx=CHILD_CONTEXT,
                n_gpu_layers=-1,
                n_threads=CHILD_THREADS,
                n_batch=CHILD_BATCH,
                n_ubatch=CHILD_UBATCH,
                flash_attn=True,
                verbose=False,
            )
    except Exception as exc:
        conn.send(("error", f"{type(exc).__name__}: {exc}"))
        return
    conn.send(("ready",))
    try:
        while True:
            try:
                message = conn.recv()
            except (EOFError, OSError):
                return
            if not message or message[0] != "generate":
                return
            try:
                from scarecrow.live_summary_requests import output_schema

                options = message[3] if len(message) > 3 else {}
                try:
                    if options.get("kind") == "format":
                        exact = options.get("grammar")
                        if not isinstance(exact, str) or not exact:
                            raise ValueError("exact-token grammar missing")
                        constraint = (
                            {"grammar": exact}
                            if server_runtime
                            else {
                                "grammar": LlamaGrammar.from_string(
                                    exact, verbose=False
                                )
                            }
                        )
                    else:
                        schema = options.get("schema", output_schema())
                        constraint = (
                            {
                                "response_format": {
                                    "type": "json_object",
                                    "schema": schema,
                                }
                            }
                            if server_runtime
                            else {
                                "grammar": LlamaGrammar.from_json_schema(
                                    json.dumps(schema), verbose=False
                                )
                            }
                        )
                    if not server_runtime and not grammar_accepted(
                        llama_cpp, model, constraint["grammar"]
                    ):
                        raise ValueError("llama.cpp rejected the grammar")
                except Exception:
                    conn.send(("structural", "generation grammar construction failed"))
                    continue
                sampling = (
                    {
                        "temperature": 0.7,
                        "top_p": 0.80,
                        "top_k": 20,
                        "min_p": 0.0,
                        "presence_penalty": 1.5,
                        "repeat_penalty": 1.0,
                    }
                    if server_runtime
                    else {"temperature": 0.0}
                )
                response = model.create_chat_completion(
                    messages=[
                        {"role": "system", "content": message[1]},
                        {"role": "user", "content": message[2]},
                    ],
                    max_tokens=min(
                        CHILD_MAX_TOKENS, options.get("max_tokens", CHILD_MAX_TOKENS)
                    ),
                    **sampling,
                    **constraint,
                )
                conn.send(
                    (
                        "ok",
                        response["choices"][0]["message"]["content"],
                        completion_metadata(response),
                    )
                )
            except Exception as exc:
                conn.send(("error", f"{type(exc).__name__}: {exc}"))
    finally:
        if server_runtime:
            model.close()


def _owned_process_group_entry(target, conn, gguf_path, target_args):
    """Give each model child a process group that includes owned runtimes."""
    os.setsid()
    target(conn, gguf_path, *target_args)


class SpawnedChild:
    """Parent-side handle to the low-priority GGUF generation child."""

    def __init__(self, gguf_path: Path | str, *, target=None, target_args=()) -> None:
        ctx = multiprocessing.get_context("spawn")
        self._conn, child_conn = ctx.Pipe()
        self._proc = ctx.Process(
            target=_owned_process_group_entry,
            args=(target or _child_main, child_conn, str(gguf_path), target_args),
            daemon=True,
        )
        self._proc.start()
        child_conn.close()
        self.pid = int(self._proc.pid)
        self._ready = False
        self.on_ready = None
        self.last_completion_metadata = {}
        self._reap_lock = threading.Lock()

    def generate(
        self,
        system_prompt: str,
        user_content: str,
        *,
        timeout: float,
        options: dict | None = None,
    ) -> str:
        """Request one completion; raise on child error or timeout.

        ``options`` is forwarded as the request's fourth element when given.
        """
        message = ("generate", system_prompt, user_content)
        return self._exchange(
            message if options is None else (*message, options), timeout=timeout
        )

    def generate_request(self, request, *, timeout, active_clock=time.monotonic):
        """Send explicit grammar/caps; deadline counts active time only."""
        options = {"schema": request.schema, "max_tokens": request.max_tokens}
        if request.kind == "format":
            options.update(kind="format", grammar=request.grammar)
        return self._exchange(
            ("generate", request.system, request.prompt, options),
            timeout=timeout,
            active_clock=active_clock,
        )

    def _exchange(self, message, *, timeout, active_clock=time.monotonic):
        self.last_completion_metadata = {}
        if getattr(self, "_ready", False) and getattr(self, "on_ready", None):
            self.on_ready()
        deadline = active_clock() + timeout
        self._conn.send(message)
        while True:
            remaining = deadline - active_clock()
            if remaining <= 0:
                raise TimeoutError("live summary child did not answer in time")
            if not self._conn.poll(min(remaining, 0.1)):
                continue
            message = self._conn.recv()
            # The child announces a finished model load once, before any answer.
            if message != ("ready",):
                break
            self._ready = True
            if getattr(self, "on_ready", None):
                self.on_ready()
        status, value = message[:2]
        if len(message) > 2 and isinstance(message[2], dict):
            self.last_completion_metadata = completion_metadata(
                {
                    "choices": [{"finish_reason": message[2].get("finish_reason")}],
                    "usage": message[2],
                }
            )
        if status == "structural":
            from scarecrow.live_summary_requests import StructuralError

            raise StructuralError("live summary grammar unavailable")
        if status != "ok":
            raise RuntimeError(f"live summary child failed: {value}")
        self.last_completion_metadata["output_length"] = len(str(value))
        log.debug("Live summary completion metadata: %s", self.last_completion_metadata)
        return str(value)

    def close(self) -> None:
        """Kill/join the child and close the parent pipe; never raise."""
        with contextlib.suppress(Exception):
            self.signal(signal.SIGKILL)
            if self._proc.is_alive():
                self._proc.kill()
            self._proc.join(2.0)
            self._conn.close()

    def signal(self, sig: int) -> None:
        """Signal the owned process group, including its local model server."""
        process_group = os.getpgid(self.pid)
        if process_group == self.pid:
            os.killpg(process_group, sig)
        else:
            os.kill(self.pid, sig)

    def terminate_and_reap(self, timeout: float = 5.0) -> bool:
        """Prove child exit within one budget, including a SIGKILL fallback."""
        deadline = time.monotonic() + max(0.0, min(timeout, 5.0))
        if not self._reap_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return False
        try:
            with contextlib.suppress(ProcessLookupError):
                self.signal(signal.SIGTERM)
            if self._proc.is_alive():
                self._proc.join(min(0.2, max(0.0, deadline - time.monotonic())))
            with contextlib.suppress(ProcessLookupError):
                self.signal(signal.SIGKILL)
            self._proc.join(min(0.2, max(0.0, deadline - time.monotonic())))
            self._proc.join(max(0.0, deadline - time.monotonic()))
            reaped = not self._proc.is_alive() and self._proc.exitcode is not None
            if reaped:
                self._conn.close()
            return reaped
        except (OSError, ValueError):
            return False
        finally:
            self._reap_lock.release()
