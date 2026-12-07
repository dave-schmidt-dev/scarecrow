"""Live agenda document, locked coverage store, and wrap-up time rules."""

from __future__ import annotations

import json
import math
import os
import stat
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scarecrow import atomic_io
from scarecrow.live_speaker_split import split_parent
from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentRevisionConflictError,
    DocumentValidationError,
)
from scarecrow.session_layout import AGENDA, AGENDA_COVERAGE

__all__ = [
    "DEFAULT_LEAD_SECONDS",
    "MANUAL_STATES",
    "MAX_AGENDA_BYTES",
    "MAX_COVERAGE_BYTES",
    "MAX_ID_CHARS",
    "MAX_ITEMS",
    "MAX_TEXT_CHARS",
    "SCHEMA",
    "AgendaDocument",
    "AgendaItem",
    "AgendaStore",
    "CoverageStore",
    "uncovered_priority",
    "validate",
    "wrap_up_due",
]

SCHEMA = 1
MAX_ITEMS = 40
MAX_ID_CHARS = 64
MAX_TEXT_CHARS = 200
MAX_AGENDA_BYTES = 256 * 1024
MAX_COVERAGE_BYTES = 4 * 1024 * 1024
DEFAULT_LEAD_SECONDS = 300
MANUAL_STATES = frozenset({"done", "open"})

_AGENDA_KEYS = frozenset({"schema", "revision", "items", "planned_end"})
_ITEM_KEYS = frozenset({"id", "text", "priority", "manual"})
_AGENDA_LOCKS: dict[str, threading.Lock] = {}
_AGENDA_LOCKS_GUARD = threading.Lock()


def _agenda_lock_for(session_dir: Path) -> threading.Lock:
    """Return the process-local lock for one recording's agenda file."""
    key = str(session_dir.absolute())
    with _AGENDA_LOCKS_GUARD:
        return _AGENDA_LOCKS.setdefault(key, threading.Lock())


def _reject_json_constant(value: str) -> None:
    """Reject non-standard JSON constants such as NaN and Infinity."""
    raise ValueError(f"invalid JSON constant: {value}")


def _require_bounded_text(value: object, field_name: str, max_chars: int) -> str:
    """Validate a required non-empty string within ``max_chars``."""
    if type(value) is not str:
        raise DocumentValidationError(f"{field_name} must be a string")
    if "\x00" in value or not value.strip():
        raise DocumentValidationError(f"{field_name} must be a non-empty string")
    if len(value) > max_chars:
        raise DocumentValidationError(
            f"{field_name} exceeds maximum length of {max_chars} characters"
        )
    return value


def _require_non_negative_float(value: object, field_name: str) -> float:
    """Validate a finite non-negative number (rejecting booleans)."""
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise DocumentValidationError(
            f"{field_name} must be a finite non-negative number"
        )
    return float(value)


def _require_non_negative_int(value: object, field_name: str) -> int:
    """Validate a non-negative integer (rejecting booleans)."""
    if type(value) is not int or value < 0:
        raise DocumentValidationError(f"{field_name} must be a non-negative integer")
    return value


@dataclass(frozen=True, slots=True)
class AgendaItem:
    """One ordered item in a recording's live agenda."""

    id: str
    text: str
    priority: bool = False
    manual: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-serializable dictionary representation."""
        return {
            "id": self.id,
            "text": self.text,
            "priority": self.priority,
            "manual": self.manual,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> AgendaItem:
        """Validate and construct an :class:`AgendaItem` from a mapping."""
        return _validate_item(data)

    def __getitem__(self, key: str) -> object:
        return self.to_dict()[key]

    def get(self, key: str, default: object = None) -> object:
        """Return field ``key`` or ``default`` when absent."""
        return self.to_dict().get(key, default)


@dataclass(frozen=True, slots=True)
class AgendaDocument:
    """Canonical revisioned live agenda document for one recording."""

    schema: int = SCHEMA
    revision: int = 0
    items: tuple[AgendaItem, ...] = ()
    planned_end: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", tuple(self.items))

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-serializable dictionary representation."""
        return {
            "schema": self.schema,
            "revision": self.revision,
            "items": [item.to_dict() for item in self.items],
            "planned_end": self.planned_end,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> AgendaDocument:
        """Validate and construct an :class:`AgendaDocument` from a mapping."""
        return validate(data)

    def __getitem__(self, key: str) -> object:
        return self.to_dict()[key]

    def get(self, key: str, default: object = None) -> object:
        """Return field ``key`` or ``default`` when absent."""
        return self.to_dict().get(key, default)


def _validate_item(raw: object) -> AgendaItem:
    """Validate one raw agenda item mapping or :class:`AgendaItem`."""
    if isinstance(raw, AgendaItem):
        raw = raw.to_dict()
    if not isinstance(raw, Mapping):
        raise DocumentValidationError("agenda item must be an object")
    unknown = set(raw.keys()) - _ITEM_KEYS
    if unknown:
        raise DocumentValidationError(
            f"unknown agenda item field(s): {', '.join(sorted(unknown))}"
        )
    item_id = _require_bounded_text(raw.get("id"), "agenda item id", MAX_ID_CHARS)
    text = _require_bounded_text(raw.get("text"), "agenda item text", MAX_TEXT_CHARS)
    if "priority" in raw:
        priority = raw["priority"]
        if type(priority) is not bool:
            raise DocumentValidationError("agenda item priority must be a boolean")
    else:
        priority = False
    manual = raw.get("manual")
    if manual is not None and (type(manual) is not str or manual not in MANUAL_STATES):
        raise DocumentValidationError(
            "agenda item manual mark must be null, 'done', or 'open'"
        )
    return AgendaItem(id=item_id, text=text, priority=priority, manual=manual)


def validate(payload: Mapping[str, object] | AgendaDocument) -> AgendaDocument:
    """Validate an agenda payload and return a normalized :class:`AgendaDocument`.

    Raises:
        DocumentValidationError: On invalid types, unknown keys, duplicate ids,
            bad manual/priority/planned_end values, or text/id length violations.
        DocumentCapacityError: When ``items`` exceeds :data:`MAX_ITEMS` (40).
    """
    if isinstance(payload, AgendaDocument):
        payload = payload.to_dict()
    if not isinstance(payload, Mapping):
        raise DocumentValidationError("agenda payload must be an object")
    unknown = set(payload.keys()) - _AGENDA_KEYS
    if unknown:
        raise DocumentValidationError(
            f"unknown agenda field(s): {', '.join(sorted(unknown))}"
        )
    if "schema" in payload:
        schema = payload["schema"]
        if type(schema) is not int or schema != SCHEMA:
            raise DocumentValidationError(f"unsupported agenda schema: {schema!r}")
    if "revision" in payload:
        revision = _require_non_negative_int(payload["revision"], "revision")
    else:
        revision = 0
    if "items" not in payload:
        raise DocumentValidationError("agenda payload requires 'items'")
    items_raw = payload["items"]
    if isinstance(items_raw, (str, bytes, Mapping)) or not isinstance(
        items_raw, (list, tuple)
    ):
        raise DocumentValidationError("agenda items must be a list")
    if len(items_raw) > MAX_ITEMS:
        raise DocumentCapacityError(
            f"agenda exceeds maximum of {MAX_ITEMS} items ({len(items_raw)})"
        )
    validated_items: list[AgendaItem] = []
    seen_ids: set[str] = set()
    for raw_item in items_raw:
        item = _validate_item(raw_item)
        if item.id in seen_ids:
            raise DocumentValidationError(f"duplicate agenda item id: {item.id!r}")
        seen_ids.add(item.id)
        validated_items.append(item)
    planned_end_raw = payload.get("planned_end")
    planned_end = (
        None
        if planned_end_raw is None
        else _require_non_negative_float(planned_end_raw, "planned_end")
    )
    return AgendaDocument(
        schema=SCHEMA,
        revision=revision,
        items=tuple(validated_items),
        planned_end=planned_end,
    )


def _read_regular_bounded(path: Path, max_bytes: int) -> bytes:
    """Read a regular non-symlink file up to ``max_bytes``."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise DocumentCorruptError("sidecar must be a regular file")
        if info.st_size > max_bytes:
            raise DocumentCorruptError("sidecar exceeds maximum byte budget")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise DocumentCorruptError("sidecar exceeds maximum byte budget")
        return data
    finally:
        os.close(fd)


class AgendaStore:
    """Revisioned persistence store for one recording's live agenda document."""

    def __init__(self, session_dir: Path | str) -> None:
        self._session_dir = Path(session_dir)

    def load(self) -> AgendaDocument:
        """Load the current agenda document, or an empty revision-0 document if absent.

        Raises:
            DocumentCorruptError: When the file exists (or is a symlink/unreadable)
                with malformed JSON, an unknown schema, or invalid contents.
        """
        path = AGENDA.at(self._session_dir)
        try:
            raw = _read_regular_bounded(path, MAX_AGENDA_BYTES)
        except FileNotFoundError:
            if os.path.lexists(path):
                raise DocumentCorruptError(
                    "agenda sidecar is a broken symlink"
                ) from None
            return AgendaDocument(schema=SCHEMA, revision=0, items=(), planned_end=None)
        except DocumentCorruptError:
            raise
        except OSError as exc:
            raise DocumentCorruptError(f"agenda sidecar unreadable: {exc}") from exc

        try:
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise DocumentCorruptError("malformed agenda JSON") from exc

        if not isinstance(data, dict):
            raise DocumentCorruptError("agenda root must be a JSON object")
        if "schema" not in data or type(data["schema"]) is not int:
            raise DocumentCorruptError("missing or invalid agenda schema")
        if data["schema"] != SCHEMA:
            raise DocumentCorruptError(f"unknown agenda schema: {data['schema']}")
        if "revision" not in data or "items" not in data:
            raise DocumentCorruptError("agenda missing required revision or items")
        try:
            return validate(data)
        except (DocumentValidationError, DocumentCapacityError) as exc:
            raise DocumentCorruptError(str(exc)) from exc

    def replace(
        self,
        payload: Mapping[str, object] | AgendaDocument,
        expected_revision: int,
    ) -> AgendaDocument:
        """Replace the agenda document when ``expected_revision`` matches.

        Refuses to overwrite a corrupt file or a stale revision, increments the
        revision on success, and writes atomically with mode ``0o600``.
        """
        _require_non_negative_int(expected_revision, "expected_revision")
        with _agenda_lock_for(self._session_dir):
            current = self.load()
            validated = validate(payload)
            if current.revision != expected_revision:
                raise DocumentRevisionConflictError(
                    f"expected agenda revision {expected_revision}, "
                    f"found {current.revision}"
                )
            updated = AgendaDocument(
                schema=SCHEMA,
                revision=current.revision + 1,
                items=validated.items,
                planned_end=validated.planned_end,
            )
            encoded = (
                json.dumps(
                    updated.to_dict(), ensure_ascii=False, sort_keys=True, indent=2
                )
                + "\n"
            )
            if len(encoded.encode("utf-8")) > MAX_AGENDA_BYTES:
                raise DocumentCapacityError("agenda exceeds maximum byte budget")
            atomic_io.atomic_write_text(
                AGENDA.at(self._session_dir), encoded, mode=0o600
            )
            return updated


def _empty_coverage() -> dict[str, Any]:
    """Return a fresh empty coverage document."""
    return {
        "schema": SCHEMA,
        "processed_entry_ids": [],
        "horizon_elapsed": 0.0,
        "skipped": 0,
        "citations": {},
        "line_owner": {},
        "reasons_fired": [],
    }


def _normalize_coverage(raw: object) -> dict[str, Any]:
    """Validate and normalize a decoded coverage JSON object, or return empty."""
    if not isinstance(raw, dict) or type(raw.get("schema")) is not int:
        return _empty_coverage()
    if raw["schema"] != SCHEMA:
        return _empty_coverage()
    processed_raw = raw.get("processed_entry_ids")
    horizon_raw = raw.get("horizon_elapsed")
    skipped_raw = raw.get("skipped")
    citations_raw = raw.get("citations")
    owner_raw = raw.get("line_owner")
    reasons_raw = raw.get("reasons_fired")
    if (
        not isinstance(processed_raw, list)
        or not all(isinstance(x, str) and x for x in processed_raw)
        or type(horizon_raw) not in (int, float)
        or not math.isfinite(horizon_raw)
        or horizon_raw < 0
        or type(skipped_raw) is not int
        or skipped_raw < 0
        or not isinstance(citations_raw, dict)
        or not isinstance(owner_raw, dict)
        or not isinstance(reasons_raw, list)
        or not all(isinstance(x, str) and x for x in reasons_raw)
    ):
        return _empty_coverage()

    citations: dict[str, list[dict[str, object]]] = {}
    for item_id, rows in citations_raw.items():
        if not isinstance(item_id, str) or not item_id or not isinstance(rows, list):
            return _empty_coverage()
        normalized_rows: list[dict[str, object]] = []
        for row in rows:
            if not isinstance(row, dict):
                return _empty_coverage()
            entry_id = row.get("entry_id")
            elapsed = row.get("elapsed")
            seconds = row.get("seconds")
            if (
                not isinstance(entry_id, str)
                or not entry_id
                or type(elapsed) not in (int, float)
                or not math.isfinite(elapsed)
                or elapsed < 0
                or type(seconds) not in (int, float)
                or not math.isfinite(seconds)
                or seconds < 0
            ):
                return _empty_coverage()
            normalized_rows.append(
                {
                    "entry_id": entry_id,
                    "elapsed": float(elapsed),
                    "seconds": float(seconds),
                }
            )
        citations[item_id] = normalized_rows

    line_owner: dict[str, str] = {}
    for entry_id, item_id in owner_raw.items():
        if (
            not isinstance(entry_id, str)
            or not entry_id
            or not isinstance(item_id, str)
            or not item_id
        ):
            return _empty_coverage()
        line_owner[entry_id] = item_id

    return {
        "schema": SCHEMA,
        "processed_entry_ids": list(dict.fromkeys(processed_raw)),
        "horizon_elapsed": float(horizon_raw),
        "skipped": skipped_raw,
        "citations": citations,
        "line_owner": line_owner,
        "reasons_fired": list(dict.fromkeys(reasons_raw)),
    }


def _parse_citation_row(
    item_id: str | None, row: object
) -> tuple[str, str, float, float]:
    """Normalize one citation entry into ``(item_id, entry_id, elapsed, seconds)``."""
    if isinstance(row, Mapping):
        resolved_item = item_id if item_id is not None else row.get("item_id")
        entry_id = row.get("entry_id")
        elapsed = row.get("elapsed", 0.0)
        seconds = row.get("seconds", 0.0)
    elif isinstance(row, tuple) and len(row) == 4 and item_id is None:
        resolved_item, entry_id, elapsed, seconds = row
    elif isinstance(row, tuple) and len(row) == 3 and item_id is not None:
        resolved_item = item_id
        entry_id, elapsed, seconds = row
    else:
        raise DocumentValidationError("invalid citation entry")
    return (
        _require_bounded_text(resolved_item, "citation item_id", MAX_ID_CHARS),
        _require_bounded_text(entry_id, "citation entry_id", 256),
        _require_non_negative_float(elapsed, "citation elapsed"),
        _require_non_negative_float(seconds, "citation seconds"),
    )


def _normalize_citation_args(
    citations: object, entries: object
) -> list[tuple[str, str, float, float]]:
    """Accept mapping, item+entries, flat list, or single citation record."""
    normalized: list[tuple[str, str, float, float]] = []
    if entries is not None:
        item_id = _require_bounded_text(citations, "citation item_id", MAX_ID_CHARS)
        if isinstance(entries, (str, bytes, Mapping)) or not isinstance(
            entries, Iterable
        ):
            raise DocumentValidationError("citation entries must be iterable")
        for row in entries:
            normalized.append(_parse_citation_row(item_id, row))
        return normalized
    if isinstance(citations, Mapping):
        if "entry_id" in citations and "item_id" in citations:
            normalized.append(_parse_citation_row(None, citations))
            return normalized
        for key, rows in citations.items():
            item_id = _require_bounded_text(key, "citation item_id", MAX_ID_CHARS)
            if isinstance(rows, (str, bytes, Mapping)) or not isinstance(
                rows, Iterable
            ):
                raise DocumentValidationError("citation entries must be iterable")
            for row in rows:
                normalized.append(_parse_citation_row(item_id, row))
        return normalized
    if isinstance(citations, (str, bytes)) or not isinstance(citations, Iterable):
        raise DocumentValidationError("citations must be a mapping or iterable")
    for row in citations:
        normalized.append(_parse_citation_row(None, row))
    return normalized


class CoverageStore:
    """Thread-safe coverage sidecar store for one active recording."""

    def __init__(self, session_dir: Path | str) -> None:
        self._session_dir = Path(session_dir)
        self._lock = threading.Lock()
        self._closed = False

    @property
    def closed(self) -> bool:
        """Whether :meth:`close` has been called on this store."""
        with self._lock:
            return self._closed

    def close(self) -> None:
        """Mark the store closed so subsequent writes are dropped."""
        with self._lock:
            self._closed = True

    def _read_unlocked(self) -> dict[str, Any]:
        """Read and normalize the coverage sidecar, falling back to empty."""
        path = AGENDA_COVERAGE.at(self._session_dir)
        try:
            raw = _read_regular_bounded(path, MAX_COVERAGE_BYTES)
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (
            OSError,
            DocumentCorruptError,
            UnicodeDecodeError,
            ValueError,
            RecursionError,
        ):
            return _empty_coverage()
        return _normalize_coverage(data)

    def _write_unlocked(self, state: dict[str, Any]) -> None:
        """Persist ``state`` atomically with owner-only permissions."""
        encoded = json.dumps(state, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        atomic_io.atomic_write_text(
            AGENDA_COVERAGE.at(self._session_dir), encoded, mode=0o600
        )

    def load(self) -> dict[str, Any]:
        """Return the current coverage state, or empty if absent or unreadable."""
        with self._lock:
            return self._read_unlocked()

    def add_citations(
        self, citations: object, entries: object = None
    ) -> dict[str, Any]:
        """Add citations while preserving first line ownership and de-duplicating."""
        rows = _normalize_citation_args(citations, entries)
        with self._lock:
            state = self._read_unlocked()
            if self._closed or not rows:
                return state
            changed = False
            for item_id, entry_id, elapsed, seconds in rows:
                if entry_id in state["line_owner"]:
                    continue
                state["line_owner"][entry_id] = item_id
                state["citations"].setdefault(item_id, []).append(
                    {
                        "entry_id": entry_id,
                        "elapsed": elapsed,
                        "seconds": seconds,
                    }
                )
                changed = True
            if changed:
                self._write_unlocked(state)
            return state

    def mark_processed(
        self,
        entry_ids: Iterable[str] | str = (),
        horizon_elapsed: float | None = None,
        skipped: int = 0,
    ) -> dict[str, Any]:
        """Record processed entry ids, advance horizon, and accumulate skipped count."""
        raw_ids = [entry_ids] if isinstance(entry_ids, str) else list(entry_ids)
        clean_ids = [
            _require_bounded_text(entry_id, "entry_id", 256) for entry_id in raw_ids
        ]
        horizon = (
            None
            if horizon_elapsed is None
            else _require_non_negative_float(horizon_elapsed, "horizon_elapsed")
        )
        skipped_count = _require_non_negative_int(skipped, "skipped")
        with self._lock:
            state = self._read_unlocked()
            if self._closed:
                return state
            seen = set(state["processed_entry_ids"])
            for entry_id in clean_ids:
                if entry_id not in seen:
                    state["processed_entry_ids"].append(entry_id)
                    seen.add(entry_id)
            if horizon is not None:
                state["horizon_elapsed"] = max(state["horizon_elapsed"], horizon)
            state["skipped"] += skipped_count
            self._write_unlocked(state)
            return state

    def add_reason(self, reason: str) -> bool:
        """Record a fired reason idempotently; return True when newly added."""
        clean_reason = _require_bounded_text(reason, "reason", 128)
        with self._lock:
            if self._closed:
                return False
            state = self._read_unlocked()
            if clean_reason in state["reasons_fired"]:
                return False
            state["reasons_fired"].append(clean_reason)
            self._write_unlocked(state)
            return True

    def release_items(self, item_ids: Iterable[str] | str) -> dict[str, Any]:
        """Release citations and line ownership for ``item_ids`` so lines re-match."""
        raw_ids = [item_ids] if isinstance(item_ids, str) else list(item_ids)
        targets = {
            _require_bounded_text(item_id, "item_id", MAX_ID_CHARS)
            for item_id in raw_ids
        }
        with self._lock:
            state = self._read_unlocked()
            if self._closed or not targets:
                return state
            freed_lines: set[str] = set()
            for item_id in targets:
                removed_rows = state["citations"].pop(item_id, [])
                for row in removed_rows:
                    entry_id = row["entry_id"]
                    owner = state["line_owner"].get(entry_id)
                    if owner is None or owner in targets:
                        freed_lines.add(entry_id)
            for entry_id, owner in list(state["line_owner"].items()):
                if owner in targets:
                    del state["line_owner"][entry_id]
                    freed_lines.add(entry_id)
            reprocess_ids = set(freed_lines)
            for entry_id in freed_lines:
                parent = split_parent(entry_id) or entry_id.split("~", 1)[0]
                reprocess_ids.add(parent)
            state["processed_entry_ids"] = [
                entry_id
                for entry_id in state["processed_entry_ids"]
                if entry_id not in reprocess_ids
            ]
            self._write_unlocked(state)
            return state


def wrap_up_due(
    now: float,
    planned_end: float | None,
    lead_seconds: float = DEFAULT_LEAD_SECONDS,
) -> bool:
    """Return True when ``now`` is in the wrap-up lead window before ``planned_end``."""
    if planned_end is None:
        return False
    now_value = _require_non_negative_float(now, "now")
    end_value = _require_non_negative_float(planned_end, "planned_end")
    lead_value = _require_non_negative_float(lead_seconds, "lead_seconds")
    return end_value - lead_value <= now_value <= end_value


def _extract_item_state(raw_state: object) -> str | None:
    """Extract a coverage state string from a string, mapping, or object."""
    if isinstance(raw_state, str):
        return raw_state
    if isinstance(raw_state, Mapping):
        value = raw_state.get("state")
        return value if isinstance(value, str) else None
    value = getattr(raw_state, "state", None)
    return value if isinstance(value, str) else None


def uncovered_priority(
    document: AgendaDocument | Mapping[str, object],
    states: Mapping[str, object],
) -> list[str]:
    """Return priority item ids that remain uncovered after applying manual marks."""
    doc = document if isinstance(document, AgendaDocument) else validate(document)
    if not isinstance(states, Mapping):
        raise DocumentValidationError("states must be a mapping")
    uncovered: list[str] = []
    for item in doc.items:
        if not item.priority:
            continue
        if item.manual == "done":
            continue
        if item.manual == "open":
            uncovered.append(item.id)
            continue
        if _extract_item_state(states.get(item.id)) != "discussed":
            uncovered.append(item.id)
    return uncovered
