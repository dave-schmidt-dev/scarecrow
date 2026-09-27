"""
External-facing wrappers built on top of NativeImportStore: durable CloudKit zone-change
consumption and independent post-processing.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable
from pathlib import Path

from .core import NativeImportStore
from .models import (
    ChangeKind,
    NativeImportError,
    TerminalDisposition,
    ZoneChange,
    _atomic_json,
    _fsync_directory,
)


class DurableChangeConsumer:
    """Advance a change token only after every change has a terminal journal."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.dispositions_path = state_dir / "zone-dispositions.json"
        self.token_path = state_dir / "zone-token"

    def consume(
        self,
        changes: Iterable[ZoneChange],
        next_token: bytes,
        import_package: Callable[[ZoneChange], TerminalDisposition],
    ) -> list[TerminalDisposition]:
        """Classify and durably dispose of a complete fetched change page."""
        journal = self._read_journal()
        outcomes: list[TerminalDisposition] = []
        for change in changes:
            if change.kind is ChangeKind.PACKAGE:
                outcome = import_package(change)
                if outcome not in {
                    TerminalDisposition.IMPORTED,
                    TerminalDisposition.DUPLICATE,
                    TerminalDisposition.QUARANTINED,
                }:
                    raise NativeImportError("package lacks a terminal disposition")
            elif change.kind is ChangeKind.ACKNOWLEDGEMENT:
                outcome = TerminalDisposition.IGNORED_ACKNOWLEDGEMENT
            elif change.kind is ChangeKind.DELETION:
                outcome = TerminalDisposition.NOTED_DELETION
            else:
                outcome = TerminalDisposition.IGNORED_UNKNOWN
            journal[change.record_name] = outcome.value
            _atomic_json(self.dispositions_path, journal)
            outcomes.append(outcome)

        self.state_dir.mkdir(parents=True, exist_ok=True)
        temp = self.token_path.with_name(f".{self.token_path.name}.tmp")
        with temp.open("wb") as handle:
            handle.write(next_token)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self.token_path)
        _fsync_directory(self.state_dir)
        return outcomes

    def _read_journal(self) -> dict[str, str]:
        try:
            value = json.loads(self.dispositions_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as exc:
            raise NativeImportError("zone disposition journal is unreadable") from exc
        if not isinstance(value, dict):
            raise NativeImportError("zone disposition journal is malformed")
        return value


class NativePostProcessingQueue:
    """Run derived work independently while the supervisor retains ownership."""

    def __init__(self, store: NativeImportStore) -> None:
        self.store = store

    def process(
        self,
        session_dir: Path,
        processor: Callable[[Path], Iterable[str]],
    ) -> list[str]:
        """Run *processor* and persist any returned decision IDs.

        The processor is deliberately callback-driven and receives no stdin.
        Failures leave ``.active`` in the processing phase for relaunch.
        """
        decisions = sorted(set(processor(session_dir)))
        self.store.mark_processing_complete(session_dir, decisions)
        return decisions
