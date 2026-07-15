"""Runtime bootstrap helpers."""

from __future__ import annotations

import os
import warnings


def configure_runtime_environment() -> None:
    """Set environment flags needed for offline local model usage."""
    os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    warnings.filterwarnings("ignore", message=".*unauthenticated requests.*")


class ModelManager:
    """Owns process-local runtime bootstrap for daemon clients."""

    def prepare(self) -> None:
        """Initialize runtime state."""
        configure_runtime_environment()
