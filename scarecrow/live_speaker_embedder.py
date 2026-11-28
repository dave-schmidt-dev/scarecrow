"""Speaker embedding model served from a dedicated spawn child.

Live speaker detection embeds turn windows through :class:`ProcessEmbedder`,
whose child process loads the model from the local cache only, and holds it in
an :class:`EmbedderSlot` that respawns a dead child within a failure budget.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import inspect
import json
import multiprocessing
import re
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from scarecrow.speaker_library.primitives import EMBEDDING_MODEL_ID

# Failed turns a session tolerates before live speaker detection stops for it.
MAX_EMBED_FAILURES = 3
_MAX_CHECKPOINT_FILES = 512
_MAX_CHECKPOINT_BYTES = 2 * 1024 * 1024 * 1024
_MAX_IMPLEMENTATION_FILES = 2048
_MAX_IMPLEMENTATION_BYTES = 64 * 1024 * 1024


class EmbedderUnavailableError(RuntimeError):
    """The embedding child timed out or its pipe broke; it must be replaced.

    After a timeout the child may still answer the abandoned request, so the
    next reply on the pipe would belong to the wrong turn. The embedder stops
    the child instead of ever reading from that pipe again.
    """


@dataclass(frozen=True, slots=True)
class CachedEmbeddingPin:
    """Immutable identity of the locally cached checkpoint and embedder code."""

    model_id: str
    revision: str
    config_digest: str
    dimension: int = 256

    def as_dict(self) -> dict:
        """Return the JSON-safe model pin for internal enrollment checks."""
        return asdict(self)


def _cached_model_pin(model_id: str, model_cls) -> tuple[Path, CachedEmbeddingPin]:
    """Resolve and fingerprint one exact cache snapshot without network access."""
    from huggingface_hub import snapshot_download

    snapshot = Path(
        snapshot_download(repo_id=model_id, local_files_only=True)
    ).resolve()
    revision = snapshot.name
    if (
        not re.fullmatch(r"[0-9a-f]{40}", revision)
        or snapshot.parent.name != "snapshots"
    ):
        raise RuntimeError("cached model has no immutable snapshot revision")
    repo_cache = snapshot.parent.parent.resolve()
    files = sorted(path for path in snapshot.rglob("*") if path.is_file())
    if not files or len(files) > _MAX_CHECKPOINT_FILES:
        raise RuntimeError("cached model snapshot is empty")
    file_digests = {}
    checkpoint_bytes = 0
    for path in files:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(repo_cache):
            raise RuntimeError("cached model file escapes its repository cache")
        size = resolved.stat().st_size
        checkpoint_bytes += size
        if size < 0 or checkpoint_bytes > _MAX_CHECKPOINT_BYTES:
            raise RuntimeError("cached model snapshot exceeds its size bound")
        digest = hashlib.sha256()
        with resolved.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        file_digests[path.relative_to(snapshot).as_posix()] = digest.hexdigest()
    source_path = inspect.getsourcefile(model_cls)
    if source_path is None:
        raise RuntimeError("embedding implementation source is unavailable")
    package_root = Path(source_path).resolve().parents[1]
    implementation_files = sorted(package_root.rglob("*.py"))
    if (
        not implementation_files
        or len(implementation_files) > _MAX_IMPLEMENTATION_FILES
    ):
        raise RuntimeError("embedding implementation source is unavailable")
    implementation_digest = hashlib.sha256()
    implementation_bytes = 0
    for path in implementation_files:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(package_root):
            raise RuntimeError("embedding implementation file escapes its package")
        size = resolved.stat().st_size
        implementation_bytes += size
        if size < 0 or implementation_bytes > _MAX_IMPLEMENTATION_BYTES:
            raise RuntimeError("embedding implementation exceeds its size bound")
        implementation_digest.update(
            resolved.relative_to(package_root).as_posix().encode()
        )
        implementation_digest.update(b"\x00")
        file_digest = hashlib.sha256()
        with resolved.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                file_digest.update(block)
        implementation_digest.update(file_digest.digest())
    local_extraction_sources = {}
    for name in ("live_speaker_embedder.py", "managed_voice_enrollment_scoring.py"):
        path = Path(__file__).resolve().with_name(name)
        size = path.stat().st_size
        if size > 2 * 1024 * 1024:
            raise RuntimeError("local extraction configuration exceeds its size bound")
        local_extraction_sources[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    payload = {
        "model_id": model_id,
        "revision": revision,
        "files": file_digests,
        "inference": {
            "implementation": "pyannote.audio.Inference",
            "window": "whole",
            "device": "cpu",
            "input_channels": 1,
            "input_dtype": "float32",
            "amplitude_normalization": "none",
            "preprocessing_revision": (
                "scarecrow.canonical_pcm.v1/downmix-mean/pyannote-model-rate-resample"
            ),
        },
        "local_extraction_source_sha256": local_extraction_sources,
        "runtime_versions": {
            name: importlib.metadata.version(name)
            for name in ("pyannote.audio", "torch", "numpy")
        },
        "pyannote_audio_source_sha256": implementation_digest.hexdigest(),
    }
    config_digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return snapshot, CachedEmbeddingPin(
        model_id=model_id,
        revision=revision,
        config_digest=config_digest,
    )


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
        snapshot, pin = _cached_model_pin(model_id, Model)
        model = Model.from_pretrained(str(snapshot))
        if model is None:
            raise RuntimeError(f"{model_id} is not in the local cache")
        inference = Inference(model, window="whole", device=torch.device("cpu"))
    except Exception as exc:
        conn.send(("error", f"{type(exc).__name__}: {exc}"))
        return
    conn.send(("ready", pin.as_dict()))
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
            result = np.asarray(vector, dtype=np.float32).reshape(-1)
            if result.shape != (pin.dimension,) or not np.isfinite(result).all():
                raise ValueError("speaker embedding violates pinned 256-D contract")
            conn.send(("ok", result))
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
        self._dead = False
        self._pin: CachedEmbeddingPin | None = None

    def _unavailable(self, exc: BaseException) -> EmbedderUnavailableError:
        self._dead = True
        self.close()
        return EmbedderUnavailableError(f"speaker embedding child unavailable: {exc}")

    def _receive(self, timeout: float):
        try:
            if not self._conn.poll(timeout):
                raise TimeoutError("speaker embedding child did not answer in time")
            message = self._conn.recv()
        except (TimeoutError, EOFError, OSError) as exc:
            raise self._unavailable(exc) from exc
        if message[0] == "error":
            raise RuntimeError(f"speaker embedding child failed: {message[1]}")
        return message

    def embed(self, pcm: np.ndarray, sample_rate: int) -> np.ndarray:
        if self._dead:
            raise EmbedderUnavailableError("speaker embedding child was stopped")
        if not self._ready:
            try:
                ready = self._receive(self._timeouts[0])
            except RuntimeError as exc:
                raise self._unavailable(exc) from exc
            if (
                not ready
                or ready[0] != "ready"
                or len(ready) != 2
                or not isinstance(ready[1], dict)
            ):
                raise self._unavailable(RuntimeError("model pin handshake failed"))
            raw_pin = ready[1]
            try:
                pin = CachedEmbeddingPin(
                    model_id=raw_pin["model_id"],
                    revision=raw_pin["revision"],
                    config_digest=raw_pin["config_digest"],
                    dimension=raw_pin["dimension"],
                )
            except (KeyError, TypeError) as exc:
                raise self._unavailable(exc) from exc
            if (
                pin.model_id != EMBEDDING_MODEL_ID
                or not re.fullmatch(r"[0-9a-f]{40}", pin.revision)
                or not re.fullmatch(r"[0-9a-f]{64}", pin.config_digest)
                or pin.dimension != 256
            ):
                raise self._unavailable(RuntimeError("unsupported model pin"))
            self._pin = pin
            self._ready = True
        try:
            self._conn.send(
                ("embed", np.ascontiguousarray(pcm, np.float32), sample_rate)
            )
        except (OSError, ValueError) as exc:
            raise self._unavailable(exc) from exc
        result = np.asarray(self._receive(self._timeouts[1])[1], dtype=np.float64)
        if result.shape != (256,) or not np.isfinite(result).all():
            raise RuntimeError("speaker embedding violates pinned 256-D contract")
        return result

    @property
    def pin(self) -> CachedEmbeddingPin | None:
        """Return the verified child pin after its first successful load."""
        return self._pin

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


class EmbedderSlot:
    """The detector's lazily built embedder; dropped to be respawned on demand.

    ``factory`` blocks while a child loads the model, so it runs outside the
    slot lock. ``live`` says whether the asking session is still current; an
    embedder built for a session that ended meanwhile is closed, never kept.
    Lock order is slot, then the caller's lock inside ``live``.
    """

    def __init__(self, factory: Callable[[], object]) -> None:
        self._factory = factory
        self._lock = threading.Lock()
        self._embedder = None

    @property
    def current(self):
        with self._lock:
            return self._embedder

    def get(self, live: Callable[[], bool]):
        """Return the live session's embedder, building one if needed."""
        embedder = self.current
        if embedder is not None:
            return embedder if live() else None
        embedder = self._factory()
        with self._lock:
            if self._embedder is None and live():
                self._embedder = embedder
                return embedder
        embedder.close()
        return None

    def drop(self, expected: object | None = None) -> None:
        """Close the current embedder, if any; the next :meth:`get` respawns.

        With ``expected``, only that embedder is dropped: a stale failure
        handler must not close the healthy replacement a new session built.
        """
        with self._lock:
            if expected is not None and self._embedder is not expected:
                return
            embedder, self._embedder = self._embedder, None
        if embedder is not None:
            embedder.close()
