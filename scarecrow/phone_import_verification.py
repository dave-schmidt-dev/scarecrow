"""Short-lived, byte-verified index snapshots for phone import operations."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from .recording_document import (
    MAX_DOCUMENT_BYTES,
    DocumentConflictError,
    DocumentValidationError,
    RecordingDocumentError,
)
from .recording_document_io import ImportVerificationCache, _dependency

INDEX_FILENAME = ".native-import-index.json"


def _parse_index(raw: bytes) -> dict:
    """Parse one bounded, identity-checked index read."""
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise DocumentValidationError("invalid phone import index") from exc
    if not isinstance(value, dict):
        raise DocumentValidationError("invalid phone import index")
    return value


@dataclass(frozen=True)
class PhoneImportIndexSnapshot:
    """One operation's verified index bytes and identity.

    The snapshot is never persisted. Callers re-read the index at side-effect
    boundaries and before returning, comparing both identity and bytes.
    """

    root: Path
    raw: bytes
    identity: tuple[int | str, ...]
    entries: dict

    @classmethod
    def read(cls, root: Path | str) -> PhoneImportIndexSnapshot:
        """Read and parse one regular import index through the safe reader."""
        root = Path(root).resolve()
        raw, identity = _dependency(root / INDEX_FILENAME, MAX_DOCUMENT_BYTES)
        entries = _parse_index(raw)
        return cls(root=root, raw=raw, identity=identity, entries=entries)

    def directories(self) -> list[str]:
        """Return safe directory components from the verified index."""
        names: list[str] = []
        for entry in self.entries.values():
            if not isinstance(entry, dict):
                continue
            name = entry.get("directory")
            if (
                isinstance(name, str)
                and name
                and "/" not in name
                and name not in {".", ".."}
                and not name.startswith(".")
            ):
                names.append(name)
        return names

    def entry(self, session_id: str) -> dict | None:
        """Return one private copy of a canonical row, when present."""
        value = self.entries.get(session_id)
        return dict(value) if isinstance(value, dict) else None

    def assert_current(self, cache: ImportVerificationCache | None = None) -> None:
        """Reject any concurrent byte or identity change and invalidate proofs."""
        try:
            raw, identity = _dependency(self.root / INDEX_FILENAME, MAX_DOCUMENT_BYTES)
        except (OSError, ValueError, RecordingDocumentError) as exc:
            self._invalidate(cache)
            raise DocumentConflictError("phone import index changed") from exc
        if raw != self.raw or identity != self.identity:
            self._invalidate(cache)
            raise DocumentConflictError("phone import index changed")

    @contextmanager
    def verify_current_on_exit(
        self, cache: ImportVerificationCache | None = None
    ) -> Iterator[None]:
        """Check the index on success without masking an operation failure.

        A failed check still invalidates phone proofs. If the guarded operation
        already failed, preserve that error and suppress only the secondary
        index conflict. Successful operations still require a current index.
        """
        try:
            yield
        except BaseException:
            with suppress(DocumentConflictError):
                self.assert_current(cache)
            raise
        else:
            self.assert_current(cache)

    def _invalidate(self, cache: ImportVerificationCache | None) -> None:
        if cache is None:
            return
        # Phone proofs bind the import index. Audio-import proofs are separate
        # and deliberately survive changes to this phone-only index.
        with cache.lock:
            cache.proofs.clear()
