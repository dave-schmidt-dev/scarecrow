"""Speaker embedding model served from a dedicated spawn child.

Live speaker detection embeds turn windows through :class:`ProcessEmbedder`,
whose child process loads the model from the local cache only.
"""

from __future__ import annotations

import contextlib
import multiprocessing

import numpy as np

from scarecrow.speaker_library.primitives import EMBEDDING_MODEL_ID


def _child_main(conn, model_id: str) -> None:  # pragma: no cover - spawn child
    """Load the embedding model and serve ``("embed", pcm, rate)`` requests."""
    import os
    import warnings

    os.environ["HF_HUB_OFFLINE"] = "1"  # local cache only; never download here
    warnings.filterwarnings("ignore")
    try:
        import torch
        from pyannote.audio import Inference, Model

        torch.set_num_threads(1)
        model = Model.from_pretrained(model_id)
        if model is None:
            raise RuntimeError(f"{model_id} is not in the local cache")
        inference = Inference(model, window="whole", device=torch.device("cpu"))
    except Exception as exc:
        conn.send(("error", f"{type(exc).__name__}: {exc}"))
        return
    conn.send(("ready",))
    while True:
        try:
            message = conn.recv()
        except (EOFError, OSError):
            return
        if not message or message[0] != "embed":
            return
        try:
            wave = torch.from_numpy(np.asarray(message[1], dtype=np.float32))[None]
            vector = inference({"waveform": wave, "sample_rate": int(message[2])})
            conn.send(("ok", np.asarray(vector, dtype=np.float32).reshape(-1)))
        except Exception as exc:
            conn.send(("error", f"{type(exc).__name__}: {exc}"))


class ProcessEmbedder:
    """Embedding model in a dedicated ``multiprocessing`` spawn child.

    Needs only ``embed(pcm, rate)`` and a bounded, non-raising ``close()``;
    the child's model load is awaited by the first :meth:`embed`.
    """

    def __init__(self, load_timeout: float = 120.0, job_timeout: float = 15.0):
        ctx = multiprocessing.get_context("spawn")
        self._conn, child = ctx.Pipe()
        self._proc = ctx.Process(
            target=_child_main, args=(child, EMBEDDING_MODEL_ID), daemon=True
        )
        self._proc.start()
        child.close()
        self._timeouts = (load_timeout, job_timeout)
        self.job_timeout = job_timeout
        self._ready = False

    def _receive(self, timeout: float):
        if not self._conn.poll(timeout):
            raise TimeoutError("speaker embedding child did not answer in time")
        message = self._conn.recv()
        if message[0] == "error":
            raise RuntimeError(f"speaker embedding child failed: {message[1]}")
        return message

    def embed(self, pcm: np.ndarray, sample_rate: int) -> np.ndarray:
        if not self._ready:
            self._receive(self._timeouts[0])
            self._ready = True
        self._conn.send(("embed", np.ascontiguousarray(pcm, np.float32), sample_rate))
        return np.asarray(self._receive(self._timeouts[1])[1], dtype=np.float64)

    def close(self, timeout: float = 2.0) -> None:
        """Stop the child: terminate, then kill, both bounded; never raise.

        No polite stop message: a send can block while an unread embed request
        fills the pipe, which would hang Stop.
        """
        with contextlib.suppress(Exception):
            for stop in (self._proc.terminate, self._proc.kill):
                if self._proc.is_alive():
                    stop()
                    self._proc.join(timeout / 3)
        with contextlib.suppress(Exception):
            self._conn.close()
