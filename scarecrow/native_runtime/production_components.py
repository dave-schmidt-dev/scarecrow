"""Passive dependency observations and the production selected-GGUF owner."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import suppress
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow.components.assets import Asset, LoadReceipt
from scarecrow.components.gguf_metadata import QWEN4_ARCHITECTURES
from scarecrow.components.types import (
    ComponentRole,
    Observation,
    ReadinessState,
)

if TYPE_CHECKING:
    from scarecrow.summarizer.backends import SummaryJob

_DEPENDENCIES = {
    ComponentRole.TRANSCRIPTION: "speech-stack",
    ComponentRole.DIARIZATION: "pyannote-audio",
    ComponentRole.VOICE_IDENTIFICATION: "pyannote-audio",
    ComponentRole.SUMMARIZATION: "llama-server",
}
# Voice embeddings are bundled in the existing pyannote diarization pipeline.
_OWNER_ID = "native-bridge-summarizer"
_RUNTIME = "llama-cpp-python"
_QWEN_RUNTIME = "llama-server"
_VERIFY_CONTEXT = 2048


def _runtime_for_asset(asset: Asset) -> str:
    """Keep legacy selected GGUFs on their established Python runtime."""
    return (
        _QWEN_RUNTIME
        if asset.metadata.architecture in QWEN4_ARCHITECTURES
        else _RUNTIME
    )


class InstalledDependencyProbe:
    """Report installed package metadata without probing or starting runtimes."""

    def __init__(self, *, clock: Callable[[], float] = time.time):
        self._clock = clock

    async def observe(self, role: ComponentRole) -> Observation:
        """Return missing-dependency evidence or truthful unknown runtime state."""
        await asyncio.sleep(0)
        dependency = _DEPENDENCIES[role]
        now = self._clock()
        if role == ComponentRole.SUMMARIZATION:
            from scarecrow.summarizer.llama_server_backend import (
                _server_version,
                resolve_server_binary,
            )

            try:
                binary = resolve_server_binary()
                version = _server_version(binary)
            except FileNotFoundError:
                return Observation(
                    role,
                    ReadinessState.MISSING_DEPENDENCY,
                    now,
                    "local llama-server runtime lookup",
                    dependency="llama-server 1.1.1 or newer",
                )
            except RuntimeError:
                return Observation(
                    role,
                    ReadinessState.MISSING_DEPENDENCY,
                    now,
                    "local llama-server compatibility check",
                    dependency="llama-server 1.1.1 or newer",
                )
            version_text = ".".join(map(str, version))
            return Observation(
                role,
                ReadinessState.UNKNOWN,
                now,
                f"installed llama-server {version_text}; runtime identity unavailable",
            )
        try:
            version = metadata.version(dependency)
        except metadata.PackageNotFoundError:
            return Observation(
                role,
                ReadinessState.MISSING_DEPENDENCY,
                now,
                "installed package metadata",
                dependency=dependency,
            )
        except Exception:
            return Observation(
                role,
                ReadinessState.ERROR,
                now,
                "installed package metadata unavailable",
            )
        return Observation(
            role,
            ReadinessState.UNKNOWN,
            now,
            f"installed {dependency} {version}; runtime identity unavailable",
        )


class NativeSummarizerProcessingOwner:
    """Verify one explicitly selected GGUF and build admitted pinned backends."""

    owner_id = _OWNER_ID

    def verify(self, asset: Asset, progress: Callable[[str], None]) -> LoadReceipt:
        """Load and close the named asset only, returning non-synthetic evidence."""
        from scarecrow import config
        from scarecrow.summarizer.backends import GenerationSettings, _GgufBackend

        backend = _GgufBackend(
            Path(asset.path),
            _VERIFY_CONTEXT,
            GenerationSettings.for_asset(
                asset,
                config.SUMMARIZER_OUTPUT_BUDGET,
                chars_per_token=config.SUMMARIZER_CHARS_PER_TOKEN,
            ),
        )
        try:
            progress("Loading explicitly selected summarizer")
            backend.load()
            progress("Selected summarizer loaded")
        except BaseException:
            with suppress(BaseException):
                progress("Closing verification backend")
            with suppress(Exception):
                backend.close()
            raise
        try:
            progress("Closing verification backend")
        finally:
            backend.close()
        return LoadReceipt(
            self.owner_id, asset.sha256, _runtime_for_asset(asset), False
        )

    def create_backend(self, job: SummaryJob, ctx_size: int):
        """Create the backend from the admitted asset and frozen generation."""
        asset = job.selection.asset
        receipt = job.selection.receipt
        if (
            asset is None
            or job.selection.invalidated
            or receipt is None
            or receipt.owner_id != self.owner_id
            or receipt.asset_sha256 != asset.sha256
            or receipt.runtime != _runtime_for_asset(asset)
            or receipt.synthetic
        ):
            raise ValueError("A verified pinned selection is required")
        if type(ctx_size) is not int or not 0 < ctx_size <= 524288:
            raise ValueError("Invalid context size")
        # Content identity is rechecked by validate_summary_job in _create_backend.
        # The model runs in a killable child so a hung generate cannot block
        # Process; each call is bounded by SUMMARY_CALL_TIMEOUT.
        from scarecrow.archive_model_worker import ChildGgufBackend

        return ChildGgufBackend(job, ctx_size)
