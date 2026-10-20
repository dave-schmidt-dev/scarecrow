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

from scarecrow.config import config
from scarecrow.live_summary_context import CONTEXT_REBASE_INPUT_BYTES
from scarecrow.prior_context.block import LIVE_MAX_CHARS, build_block
from scarecrow.prior_context.library import is_available, resolve
from scarecrow.prior_context.signature import read_cached
from scarecrow.prior_context.store import FILENAME, read_links

log = logging.getLogger(__name__)


def live_prior_block(session_dir: Path, max_chars: int | None = None) -> str:
    """Return the live block for *session_dir* (``""`` without usable links)."""
    session_dir = Path(session_dir)
    links = read_links(session_dir).confirmed()
    if not links:
        return ""
    sources = []
    for link in links:
        path = resolve(session_dir.parent, link.target_key, link.address)
        if path is None or not is_available(None, path):
            continue
        signature = read_cached(path)
        if signature is not None and signature.recording_key == link.target_key:
            sources.append(signature.source())
    budget = config.PRIOR_CONTEXT_LIVE_MAX_CHARS if max_chars is None else max_chars
    budget = max(0, min(LIVE_MAX_CHARS, int(budget)))
    return build_block(
        sources, terms=(), max_chars=budget, max_bytes=CONTEXT_REBASE_INPUT_BYTES
    ).text


def prior_digest(block: str) -> str:
    """Digest of the live block; empty for no block (signatures unchanged)."""
    return hashlib.sha256(block.encode("utf-8")).hexdigest() if block else ""


class LiveSummaryPriorMixin:
    """Poll the link sidecar and expose the block and its digest."""

    _prior_block: str = ""
    _prior_digest: str = ""
    _prior_stat: tuple | None = None

    def _reset_prior(self) -> None:
        self._prior_block, self._prior_digest, self._prior_stat = "", "", None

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
        if stat == self._prior_stat:
            return
        try:
            block = live_prior_block(Path(directory))
        except Exception:
            log.warning("Live prior-context block unavailable", exc_info=True)
            block = ""
        with self._lock:
            if self._session_dir != directory:
                return
            self._prior_stat = stat
            self._prior_block = block
            self._prior_digest = prior_digest(block)

    def _with_prior(self, system: str) -> str:
        """Append the current block to a live system prompt."""
        return f"{system}\n\n{self._prior_block}" if self._prior_block else system
