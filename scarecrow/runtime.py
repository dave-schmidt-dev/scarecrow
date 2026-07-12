"""Runtime bootstrap and model loading helpers."""

from __future__ import annotations

import logging
import os
import threading
import warnings

from scarecrow import config
from scarecrow.config import Config

log = logging.getLogger(__name__)


def configure_runtime_environment() -> None:
    """Set environment flags needed for offline local model usage."""
    os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    warnings.filterwarnings("ignore", message=".*unauthenticated requests.*")


class ModelManager:
    """Owns Parakeet model bootstrap."""

    def __init__(self, cfg: Config | None = None) -> None:
        self._parakeet_model = None
        self._lock = threading.Lock()
        # Serializes MLX Metal inference — the backend is not safe for
        # concurrent generate() calls from multiple threads.
        self.inference_lock = threading.Lock()
        self._cfg = cfg or config.config

    def prepare(self) -> None:
        """Initialize runtime state."""
        with self._lock:
            configure_runtime_environment()

    def get_parakeet_model(self):
        """Return the Parakeet model, loading on first use.

        In daemon mode the Transcriber routes around this entirely (the daemon
        owns the model), so reaching here means a caller bypassed the seam. It
        is only a defensive warning — still load in-process rather than hard
        fail — but it flags the invariant break for diagnosis.
        """
        if self._cfg.STT_BACKEND == "daemon":
            log.warning(
                "get_parakeet_model() called while SCARECROW_STT_BACKEND=daemon; "
                "the daemon owns the model — loading in-process anyway"
            )
        with self._lock:
            if self._parakeet_model is None:
                from parakeet_mlx import from_pretrained

                self._parakeet_model = from_pretrained(self._cfg.PARAKEET_MODEL)
            return self._parakeet_model

    def release_models(self) -> None:
        """Drop model references so process shutdown can reclaim memory."""
        with self._lock:
            self._parakeet_model = None
