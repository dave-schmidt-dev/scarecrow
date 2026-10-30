"""Confirmed earlier recordings in live summary prompts (FEAT-PRIOR-CONTEXT P3).

The scheduler polls the recording's ``prior_context.json`` sidecar (a stat
per poll; it reparses only when the file changes) and keeps a fenced block of
at most the configured 2,400 chars (within a 12 KiB rebase ceiling). It is
appended to every live system prompt, and its digest joins the context
signature, so a link change, and only a link change, triggers a context rebase.

The live block carries decisions and open tasks only, never excerpts:
excerpt choice depends on the growing transcript, which would change the
digest and rebase on every refresh. Earlier recordings are read from their
cached signatures (written at their Stop and by suggestion scans); nothing
here takes a document lock on the scheduler thread.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from time import monotonic

from scarecrow.config import config
from scarecrow.live_summary_context import CONTEXT_REBASE_INPUT_BYTES
from scarecrow.prior_context.block import LIVE_MAX_CHARS, build_block
from scarecrow.prior_context.library import is_available, resolve
from scarecrow.prior_context.signature import read_cached
from scarecrow.prior_context.store import FILENAME, read_links

log = logging.getLogger(__name__)
PRIOR_CONTEXT_LOOKUP_SECONDS = 1.0
PRIOR_CONTEXT_RETRY_SECONDS = 15.0


def _live_prior_block_result(
    session_dir: Path,
    max_chars: int | None = None,
    *,
    deadline_s: float = PRIOR_CONTEXT_LOOKUP_SECONDS,
    clock=monotonic,
) -> tuple[str, bool, int]:
    """Build a bounded block and report links deferred by its lookup budget."""
    session_dir = Path(session_dir)
    links = read_links(session_dir).confirmed()
    if not links:
        return "", True, 0
    sources = []
    deadline = clock() + deadline_s
    deferred = 0
    for index, link in enumerate(links):
        if clock() >= deadline:
            deferred = len(links) - index
            break
        path = resolve(
            session_dir.parent,
            link.target_key,
            link.address,
            deadline=deadline,
            clock=clock,
        )
        if path is None:
            if clock() >= deadline:
                deferred = len(links) - index
                break
            continue
        if clock() >= deadline:
            deferred = len(links) - index
            break
        available = is_available(None, path)
        if clock() >= deadline and not available:
            deferred = len(links) - index
            break
        if not available:
            continue
        signature = read_cached(path)
        if signature is not None and signature.recording_key == link.target_key:
            sources.append(signature.source())
        if clock() >= deadline and index + 1 < len(links):
            deferred = len(links) - index - 1
            break
    budget = config.PRIOR_CONTEXT_LIVE_MAX_CHARS if max_chars is None else max_chars
    budget = max(0, min(LIVE_MAX_CHARS, int(budget)))
    block = build_block(
        sources, terms=(), max_chars=budget, max_bytes=CONTEXT_REBASE_INPUT_BYTES
    ).text
    return block, deferred == 0, deferred


def live_prior_block(
    session_dir: Path,
    max_chars: int | None = None,
    *,
    deadline_s: float = PRIOR_CONTEXT_LOOKUP_SECONDS,
    clock=monotonic,
) -> str:
    """Return the available block, bounded by one shared lookup deadline."""
    block, _complete, _deferred = _live_prior_block_result(
        session_dir, max_chars, deadline_s=deadline_s, clock=clock
    )
    return block


def prior_digest(block: str) -> str:
    """Digest of the live block; empty for no block (signatures unchanged)."""
    return hashlib.sha256(block.encode("utf-8")).hexdigest() if block else ""


class LiveSummaryPriorMixin:
    """Poll the link sidecar and expose the block and its digest."""

    _prior_block: str = ""
    _prior_digest: str = ""
    _prior_stat: tuple | None = None
    _prior_incomplete = False
    _prior_retry_at = 0.0

    def _reset_prior(self) -> None:
        self._prior_block, self._prior_digest, self._prior_stat = "", "", None
        self._prior_incomplete, self._prior_retry_at = False, 0.0

    def _poll_prior_context(self) -> None:
        """Rebuild the block when the sidecar changes; never raises."""
        with self._lock:
            directory = self._session_dir
        if directory is None:
            return
        try:
            info = (Path(directory) / FILENAME).stat()
            stat = (info.st_size, info.st_mtime_ns, info.st_ino)
        except OSError:
            stat = None
        if stat == self._prior_stat and (
            not self._prior_incomplete or monotonic() < self._prior_retry_at
        ):
            return
        try:
            block, complete, deferred = _live_prior_block_result(Path(directory))
        except Exception:
            log.warning(
                "Live prior-context block unavailable; retrying in %.1f seconds",
                PRIOR_CONTEXT_RETRY_SECONDS,
                exc_info=True,
            )
            block = ""
            complete, deferred = False, 0
        if not complete and deferred:
            log.warning(
                "Live prior-context lookup deferred %d confirmed link(s) "
                "after its shared deadline; retrying",
                deferred,
            )
        retry_at = monotonic() + PRIOR_CONTEXT_RETRY_SECONDS if not complete else 0.0
        with self._lock:
            if self._session_dir != directory:
                return
            self._prior_stat = stat
            self._prior_block = block
            self._prior_digest = prior_digest(block)
            self._prior_incomplete = not complete
            self._prior_retry_at = retry_at

    def _with_prior(self, system: str) -> str:
        """Append the current block to a live system prompt."""
        return f"{system}\n\n{self._prior_block}" if self._prior_block else system
