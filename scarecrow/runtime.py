"""Runtime bootstrap for Scarecrow and its daemon clients."""

from __future__ import annotations

import os
import sys
import warnings


def configure_runtime_environment() -> None:
    """Set environment flags needed for offline models and macOS PDF rendering."""
    os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    if sys.platform == "darwin":
        # Homebrew's GLib libraries let WeasyPrint load on Apple Silicon.
        # Preserve an explicit user setting, which may contain additional paths.
        os.environ.setdefault("DYLD_FALLBACK_LIBRARY_PATH", "/opt/homebrew/lib")
    warnings.filterwarnings("ignore", message=".*unauthenticated requests.*")


class ModelManager:
    """Owns process-local runtime bootstrap for daemon clients."""

    def prepare(self) -> None:
        """Initialize runtime state."""
        configure_runtime_environment()
