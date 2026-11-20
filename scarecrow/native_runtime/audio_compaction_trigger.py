"""Launch and post-recording audio compaction triggers for the native runtime.

A freshly stopped recording is compacted inside the post-processing
completion callback, before the pipeline-finished event. One background
job submitted at launch or after the final lifecycle event resumes any compaction a
crash left unfinished. Both paths fail closed: a problem or exception
is logged once at WARNING and surfaced as one warning status, and the
original WAV is kept.
"""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path

from scarecrow.processing_steps import NOT_NEEDED, ProcessingSteps
from scarecrow.runtime_protocol import ProcessingStepName, RuntimeState
from scarecrow.session.audio_compaction import (
    compact_recording,
    resume_candidates,
)

logger = logging.getLogger(__name__)

FINALIZING_STATUS = "Finalizing audio…"
ORIGINAL_AUDIO_KEPT = "original audio kept"
KEPT_WARNING = "Audio compression did not finish; the original audio was kept"


def _emit_status(runtime, message: str, *, warning: bool = False) -> None:
    """Publish one status through the runtime; never raises."""
    emit = getattr(runtime, "emit_status", None)
    if callable(emit):
        with contextlib.suppress(Exception):
            emit(message, warning=warning)


def _resolve_admission(runtime, store, address: str):
    """Resolve the guarded admission for one recording address.

    Returns the admission factory, the effective address, and the recording
    directory, acquiring nothing yet. A ``current`` address-book resolution
    runs under the book's admission using the resolved address, blocking a
    rename for the whole attempt. An address the book does not know, or an
    absent book, runs under the trash fence. Any other resolution (redirect,
    stale, recovery) returns ``(None, None, None)`` and compacts nothing.
    """
    book = getattr(getattr(runtime, "capture", None), "_address_book", None)
    if book is None:
        return store.trash_fence.acquire, address, store.recordings_root / address
    resolution = book.resolve(address)
    if resolution.status == "current":
        return (
            book.admission,
            resolution.address,
            store.recordings_root / resolution.address,
        )
    if resolution.recording_id is None:
        return store.trash_fence.acquire, address, store.recordings_root / address
    return None, None, None


def _is_compactable_child(root: Path, directory: Path) -> bool:
    """True for a direct, non-symlink recording-directory child of ``root``."""
    return (
        not directory.is_symlink() and directory.is_dir() and directory.parent == root
    )


def _compact_guarded(
    runtime,
    store,
    address: str,
    *,
    announce: bool,
    warning=None,
    steps: ProcessingSteps | None = None,
) -> str | None:
    """Run one admission-guarded compaction attempt; never raises.

    Args:
        runtime: The runtime coordinator owning the recording store.
        store: The recording document store for the fence and root.
        address: The recording's directory name under the store root.
        announce: Emit the "Finalizing audio…" status before the work.
        warning: Substitute warning message naming the recording directory.
        steps: Optional foreground tracker, started only after admission.

    Returns:
        A fixed skip reason, or None when audio was compacted.
    """
    target = address
    admitted = False
    try:
        admission, target, directory = _resolve_admission(runtime, store, address)
        if admission is None or not _is_compactable_child(
            store.recordings_root, directory
        ):
            return NOT_NEEDED
        with admission(target) as held:
            # The book yields a non-current resolution while holding nothing.
            if getattr(held, "status", "current") != "current":
                return NOT_NEEDED
            admitted = True
            if announce:
                _emit_status(runtime, FINALIZING_STATUS)
            if steps is not None:
                steps.start(ProcessingStepName.COMPRESS)
            result = compact_recording(
                directory, check=lambda: store.trash_fence.check(target)
            )
    except Exception as exc:
        logger.warning("audio compaction failed for %s: %s", target, type(exc).__name__)
        _emit_status(runtime, warning or KEPT_WARNING, warning=True)
        return ORIGINAL_AUDIO_KEPT if admitted else NOT_NEEDED
    if result.problems:
        logger.warning("audio compaction problems for %s: %s", target, result.problems)
        _emit_status(runtime, warning or KEPT_WARNING, warning=True)
        return ORIGINAL_AUDIO_KEPT
    if result.compacted:
        with contextlib.suppress(Exception):
            runtime.emit_recording_audio_repaired(target)
        return None
    return NOT_NEEDED


def compact_finished_recording(
    runtime, address: str, steps: ProcessingSteps | None = None
) -> str | None:
    """Compact one freshly finished recording; fail closed, never raises.

    Args:
        runtime: The runtime coordinator owning the recording store.
        address: The recording's current directory name under the root.
        steps: Optional foreground tracker.

    Returns:
        A fixed skip reason, or None when audio was compacted.
    """
    store = getattr(runtime, "document_store", None)
    if store is None:
        return NOT_NEEDED
    return _compact_guarded(runtime, store, address, announce=True, steps=steps)


def schedule_launch_compaction_repair(runtime) -> None:
    """Queue interrupted compression at launch when capture is inactive."""
    state = getattr(runtime, "state", None)
    if isinstance(state, RuntimeState) and state not in (
        RuntimeState.RECORDING,
        RuntimeState.PAUSED,
        RuntimeState.PROCESSING,
    ):
        schedule_compaction_resume(runtime)


def schedule_compaction_resume(runtime) -> None:
    """Queue one crash-repair compaction on the shared archive executor.

    The job takes at most one unfinished recording and applies the same
    guarded compaction without the "Finalizing audio…" status. A full or
    stopping executor is ignored: the next successful run resubmits, and
    the unfinished work directory keeps its place in the resume order.
    """
    store = getattr(runtime, "document_store", None)
    executor = getattr(runtime, "_archive_executor", None)
    if store is None or executor is None:
        return
    root = store.recordings_root

    def resume() -> None:
        for directory in resume_candidates(root, limit=1):
            _compact_guarded(
                runtime,
                store,
                directory.name,
                announce=False,
                warning=(
                    "Audio compression did not finish for "
                    f"{directory.name}; the original audio was kept"
                ),
            )

    with contextlib.suppress(RuntimeError):
        executor.submit(resume)
