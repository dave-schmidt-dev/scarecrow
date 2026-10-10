"""Low-priority GGUF generation child for the live summary.

Spawned once per recording by :class:`scarecrow.live_summary.LiveSummaryScheduler`,
which suspends it with SIGSTOP whenever STT or speaker detection is busy. Small
batches keep at most one short GPU batch in flight when it stops.
"""

from __future__ import annotations

import contextlib
import multiprocessing
import os
import time
import warnings
from pathlib import Path

CHILD_THREADS = 2
CHILD_BATCH = 64
CHILD_UBATCH = 64
# Room for a full MAX_REBUILD_WORDS rebuild (~1.4 tokens/word) plus state and output.
CHILD_CONTEXT = 16384
CHILD_MAX_TOKENS = 2048


def _child_main(conn, gguf_path: str) -> None:  # pragma: no cover - spawn child
    """Load the GGUF once and serve ``("generate", system, user)`` requests."""
    os.nice(19)
    warnings.filterwarnings("ignore")
    try:
        from llama_cpp import Llama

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
    while True:
        try:
            message = conn.recv()
        except (EOFError, OSError):
            return
        if not message or message[0] != "generate":
            return
        try:
            response = model.create_chat_completion(
                messages=[
                    {"role": "system", "content": message[1]},
                    {"role": "user", "content": message[2]},
                ],
                max_tokens=CHILD_MAX_TOKENS,
                temperature=0.0,
            )
            conn.send(("ok", response["choices"][0]["message"]["content"]))
        except Exception as exc:
            conn.send(("error", f"{type(exc).__name__}: {exc}"))


class SpawnedChild:
    """Parent-side handle to the low-priority GGUF generation child."""

    def __init__(self, gguf_path: Path | str) -> None:
        ctx = multiprocessing.get_context("spawn")
        self._conn, child_conn = ctx.Pipe()
        self._proc = ctx.Process(
            target=_child_main, args=(child_conn, str(gguf_path)), daemon=True
        )
        self._proc.start()
        child_conn.close()
        self.pid = int(self._proc.pid)

    def generate(self, system_prompt: str, user_content: str, *, timeout: float) -> str:
        """Request one completion; raise on child error or timeout."""
        deadline = time.monotonic() + timeout
        self._conn.send(("generate", system_prompt, user_content))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._conn.poll(remaining):
                raise TimeoutError("live summary child did not answer in time")
            message = self._conn.recv()
            # The child announces a finished model load once, before any answer.
            if message != ("ready",):
                break
        status, value = message
        if status != "ok":
            raise RuntimeError(f"live summary child failed: {value}")
        return str(value)

    def close(self) -> None:
        """Kill/join the child and close the parent pipe; never raise."""
        with contextlib.suppress(Exception):
            if self._proc.is_alive():
                self._proc.kill()
            self._proc.join(2.0)
            self._conn.close()
