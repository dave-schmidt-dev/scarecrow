"""
The .active marker lifecycle for NativeImportStore: processing completion, decision
resolution, and archive.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from scarecrow.session import PHASE_AWAITING_DECISION

from .models import NativeImportError, _atomic_json


class _MarkerMixin:
    """
    The .active marker lifecycle for NativeImportStore: processing completion, decision
    resolution, and archive.
    """

    def mark_processing_complete(
        self, session_dir: Path, pending_decisions: Iterable[str]
    ) -> None:
        """Persist processing completion; retain ownership for decisions."""
        pending = sorted(set(pending_decisions))
        # Processing completion is not archival. With no decisions there is
        # no resolution action that could otherwise close ownership, so keep
        # an explicit archive-required state rather than silently releasing.
        self._update_marker(
            session_dir,
            phase=PHASE_AWAITING_DECISION,
            processing_complete=True,
            pending_decisions=pending,
            resolved_decisions=[],
            archive_required=not pending,
        )

    def resolve_decision(self, session_dir: Path, decision_id: str) -> bool:
        """Resolve one durable decision, clearing ownership only after the last."""
        marker = self._read_marker(session_dir)
        if marker.get("owner") != "native-import-supervisor":
            raise NativeImportError("active marker belongs to another owner domain")
        pending = set(marker.get("pending_decisions", []))
        if decision_id not in pending:
            raise NativeImportError(f"unknown pending decision: {decision_id}")
        pending.remove(decision_id)
        resolved = set(marker.get("resolved_decisions", []))
        resolved.add(decision_id)
        if not pending and marker.get("processing_complete") is True:
            (session_dir / ".active").unlink(missing_ok=True)
            return True
        self._update_marker(
            session_dir,
            phase=PHASE_AWAITING_DECISION,
            processing_complete=marker.get("processing_complete") is True,
            pending_decisions=sorted(pending),
            resolved_decisions=sorted(resolved),
        )
        return False

    def archive(self, session_dir: Path) -> None:
        """Explicit user archive is the sole override for unresolved decisions."""
        marker = self._read_marker(session_dir)
        if marker.get("owner") != "native-import-supervisor":
            raise NativeImportError("active marker belongs to another owner domain")
        (session_dir / ".active").unlink(missing_ok=True)

    @staticmethod
    def _read_marker(session_dir: Path) -> dict:
        try:
            value = json.loads((session_dir / ".active").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise NativeImportError("active marker is unreadable") from exc
        if not isinstance(value, dict):
            raise NativeImportError("active marker is malformed")
        return value

    @staticmethod
    def _write_active_marker(session_dir: Path, *, phase: str) -> None:
        marker = {
            "pid": os.getpid(),
            "start": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "phase": phase,
            "owner": "native-import-supervisor",
        }
        try:
            import psutil

            marker["create_time"] = psutil.Process().create_time()
        except (ImportError, OSError):
            pass
        _atomic_json(session_dir / ".active", marker)

    def _update_marker(self, session_dir: Path, **updates: object) -> None:
        marker = self._read_marker(session_dir)
        if marker.get("owner") != "native-import-supervisor":
            raise NativeImportError("active marker belongs to another owner domain")
        marker.update(updates)
        _atomic_json(session_dir / ".active", marker)
