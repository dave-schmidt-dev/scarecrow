"""Document v3 append-safe live prefix with per-turn guards.

The live prefix is the byte-exact ``transcript.jsonl`` being appended. Anchors
(line index and per-line digest) stay valid across appends, so human history is
bound to the prefix, not to a whole-file hash. Machine fields live in a separate
bounded stream; precedence is field specific: protected human text, visibility
and speaker survive every machine update. Clock spans are stored exactly as
supplied and never inferred from elapsed time or arrival order.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, replace
from pathlib import Path

from .recording_document import (
    MAX_DOCUMENT_BYTES,
    MAX_ENTRY_TEXT_BYTES,
    DocumentConflictError,
    DocumentCorruptError,
    DocumentReadOnlyError,
    DocumentValidationError,
    RecordingDocument,
    RecordingEntry,
    compute_digest,
    validate_corrections,
)
from .recording_document_io import display_segments_of, parse_source_entries
from .recording_document_projection import (
    METADATA_KEYS,
    VOICE_KEY,
    apply_projection,
    project_recording_document,
    validate_projection_metadata,
)
from .recording_machine_projection import (
    MachineStream,
    validate_machine_fields,
)

log = logging.getLogger(__name__)

LIVE_SCHEMA = "recording_live_v3"
IMPORT_MARKERS = ("iphone_events.jsonl", "phone_import.json")


class StaleGenerationError(DocumentConflictError):
    """Caller addressed an older capture generation; nothing was written."""


class ChangedPrefixError(DocumentConflictError):
    """Accepted prefix differs from the supplied bytes/anchors; no recovery."""


class TruncatedTailError(DocumentConflictError):
    """Durable bytes are a strict prefix of the accepted live prefix."""


class OutOfOrderError(DocumentConflictError):
    """Turn position is beyond the accepted prefix; gaps are never filled."""


def live_protection_reason(session_dir: Path, archived: bool = False) -> str | None:
    """Imported or archived recordings are never live-appendable."""
    if archived:
        return "archived recording is read-only"
    if any((session_dir / name).exists() for name in IMPORT_MARKERS):
        return "imported recording is read-only"
    return None


@dataclass(frozen=True, slots=True)
class LiveTurn:
    """One accepted turn: stable id, raw JSONL event and optional exact clock."""

    turn_id: str
    event: dict
    clock: dict | None = None
    span_map: dict | None = None
    # Exact bytes written to transcript.jsonl for this event. When supplied the
    # live prefix is byte-identical to the file, so ids and digests match a
    # re-read; otherwise the canonical compact form is used.
    raw: bytes | None = None


@dataclass(frozen=True, slots=True)
class LiveReceipt:
    """Outcome of one guarded append or machine update."""

    status: str  # accepted | duplicate | updated
    count: int
    prefix_digest: str
    suppressed: tuple[str, ...] = ()


def _line(event: dict) -> bytes:
    return (
        json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    ).encode()


class LiveRecording:
    """In-memory v3 live document; callers own locking and durable publication."""

    def __init__(
        self,
        recording_id: str,
        generation: int = 0,
        *,
        read_only_reason: str | None = None,
        machine: MachineStream | None = None,
    ) -> None:
        self.recording_id, self.generation = recording_id, generation
        self.read_only_reason = read_only_reason
        self.machine = machine or MachineStream(recording_id=recording_id)
        self._lines: list[bytes] = []
        self._turn_ids: list[str] = []
        self._turn_lines: dict[str, int] = {}
        self._line_digests: dict[str, str] = {}
        self._hash = hashlib.sha256()
        self._size = 0
        self._index = None
        self.human_revision = 0
        self.human: dict[str, dict] = {}
        self.entry_voice_overrides: dict[str, dict] = {}
        self.protected: dict[str, set[str]] = {}

    @property
    def count(self) -> int:
        return len(self._lines)

    @property
    def prefix_digest(self) -> str:
        return self._hash.copy().hexdigest()

    def source_bytes(self) -> bytes:
        return b"".join(self._lines)

    def turn_line(self, turn_id: str) -> int:
        """Source line of an accepted turn."""
        return self._turn_lines[turn_id]

    def line_turn(self, line_index: int) -> str:
        """Turn id of a source line; empty for sidecar additions."""
        return self._turn_ids[line_index] if 0 <= line_index < self.count else ""

    def projection_index(self):
        """Incremental effective entries and digest; rebuilt when dropped."""
        from .live_projection_index import LiveProjectionIndex

        if self._index is None:
            self._index = LiveProjectionIndex(self)
        return self._index

    def drop_projection_index(self) -> None:
        """Forget the incremental index; the next read rebuilds it in full."""
        self._index = None

    def _update_index(self, step) -> None:
        """Apply one incremental index step, or drop the index to rebuild it."""
        if self._index is None:
            return
        try:
            kept = step(self._index)
        except Exception:
            log.debug("live projection index dropped", exc_info=True)
            kept = False
        if not kept:
            self._index = None

    def append_turn(
        self,
        turn: LiveTurn,
        *,
        generation: int,
        expected_count: int,
        expected_prefix_digest: str,
    ) -> LiveReceipt:
        """Append exactly one turn at the guarded position, or reject explicitly."""
        if self.read_only_reason:
            raise DocumentReadOnlyError(self.read_only_reason)
        if generation != self.generation:
            raise StaleGenerationError("stale capture generation")
        data = b""
        if isinstance(turn.event, dict):
            data = turn.raw if turn.raw is not None else _line(turn.event)
        if not data.endswith(b"\n") or data.count(b"\n") != 1:
            data = b""
        if not turn.turn_id or not data or len(data) > MAX_ENTRY_TEXT_BYTES * 2:
            raise DocumentValidationError("invalid live turn")
        if turn.turn_id in self._line_digests:
            if self._line_digests[turn.turn_id] == compute_digest(data):
                return LiveReceipt("duplicate", self.count, self.prefix_digest)
            raise ChangedPrefixError("turn identity reused with different content")
        if expected_count > self.count:
            raise OutOfOrderError("turn position is beyond the accepted prefix")
        if expected_count < self.count or expected_prefix_digest != self.prefix_digest:
            raise ChangedPrefixError("append guard does not match accepted prefix")
        if self._size + len(data) > MAX_DOCUMENT_BYTES:
            raise DocumentValidationError("live prefix exceeds document capacity")
        parse_source_entries(data)  # reject malformed lines before any mutation
        machine = {}
        if turn.clock is not None:
            machine["clock"] = turn.clock
        if turn.span_map is not None:
            machine["span_map"] = turn.span_map
        clock = validate_machine_fields(machine, self.recording_id) if machine else None
        self._lines.append(data)
        self._turn_ids.append(turn.turn_id)
        self._turn_lines[turn.turn_id] = self.count - 1
        self._line_digests[turn.turn_id] = compute_digest(data)
        self._hash.update(data)
        self._size += len(data)
        if clock:
            self.machine.update(turn.turn_id, clock)
        self._update_index(lambda index: index.append(self.count - 1, data))
        return LiveReceipt("accepted", self.count, self.prefix_digest)

    def machine_update(self, turn_id: str, fields: dict, *, generation: int):
        """Record machine fields; protected human fields are reported suppressed."""
        if self.read_only_reason:
            raise DocumentReadOnlyError(self.read_only_reason)
        if generation != self.generation:
            raise StaleGenerationError("stale capture generation")
        if turn_id not in self._line_digests:
            raise OutOfOrderError("machine update for an unaccepted turn")
        self.machine.update(turn_id, fields)
        self._update_index(lambda index: index.refresh(turn_id, fields))
        blocked: set[str] = set()
        if self.protected:
            line = self._turn_lines[turn_id]
            entry_id = self.projection_index().entry_for_line(line)
            blocked = self.protected.get(entry_id, set())
        names = {"text": "text", "visible": "visible", "speaker": "speaker"}
        hit = tuple(sorted(k for k in fields if names.get(k) in blocked))
        return LiveReceipt("updated", self.count, self.prefix_digest, hit)

    def reconcile_tail(self, raw: bytes, *, recover: bool = False) -> str:
        """Compare durable bytes to the accepted prefix; recover only a truncation."""
        mine = self.source_bytes()
        if raw == mine:
            return "current"
        common = min(len(raw), len(mine))
        if raw[:common] != mine[:common] or len(raw) > len(mine):
            raise ChangedPrefixError("durable bytes differ from accepted prefix")
        if not recover:
            raise TruncatedTailError("durable tail is shorter than accepted prefix")
        keep, offset = 0, 0
        for data in self._lines:
            if offset + len(data) > len(raw):
                break
            offset, keep = offset + len(data), keep + 1
        dropped = self._turn_ids[keep:]
        self._lines, self._turn_ids = self._lines[:keep], self._turn_ids[:keep]
        for turn_id in dropped:
            del self._line_digests[turn_id]
            del self._turn_lines[turn_id]
        self._index = None
        self._hash = hashlib.sha256(self.source_bytes())
        self._size = len(self.source_bytes())
        self.machine.retain(set(self._turn_ids))
        self.generation += 1  # fences writers that still hold the old prefix
        return f"recovered:{len(dropped)}"

    def set_human_state(
        self,
        revision: int,
        corrections: dict,
        voice_entries: dict | None = None,
        protected: dict[str, set[str]] | None = None,
    ) -> None:
        """Adopt the store's human state; anchors must match the live prefix."""
        validate_corrections(corrections)
        voice_entries = voice_entries or {}
        validate_projection_metadata(
            VOICE_KEY,
            {
                "metadata_version": 1,
                "value": {"assignments": {}, "entries": voice_entries},
            },
        )
        _, entries = parse_source_entries(self.source_bytes())
        anchors = {e.entry_id: e for e in entries}
        derived: dict[str, set[str]] = {}

        def unhid(key: str, corr: dict) -> bool:
            """Visibility is protected only after an explicit human toggle."""
            prior = self.human.get(key)
            if prior is None:
                return False  # text-only edit over a machine-hidden entry
            if prior == corr:
                return "visible" in self.protected.get(key, ())
            if "visible" in self.protected.get(key, ()):
                return True
            return bool(prior.get("is_deleted") and not corr["is_deleted"])

        for key, corr in corrections.items():
            if key in METADATA_KEYS or corr.get("is_sidecar_addition"):
                continue
            entry = anchors.get(key)
            if (
                entry is None
                or corr["line_index"] != entry.line_index
                or corr["source_digest"] != entry.source_digest
            ):
                raise ChangedPrefixError("human anchor differs from live prefix")
            derived[key] = {
                f
                for f, changed in (
                    ("text", corr["text"] != entry.original_text),
                    ("visible", bool(corr["is_deleted"]) or unhid(key, corr)),
                )
                if changed
            }
        for key in voice_entries:
            derived.setdefault(key, set()).add("speaker")
        self.protected = {k: set(v) for k, v in (protected or derived).items()}
        self.human_revision = revision
        self.human = json.loads(json.dumps(corrections))
        self.entry_voice_overrides = json.loads(json.dumps(voice_entries))
        self._index = None

    def materialize(self) -> RecordingDocument:
        """Build the canonical document: raw < machine < protected human fields."""
        source_sha, entries = parse_source_entries(self.source_bytes())
        machine = self.machine.effective()
        result: list[RecordingEntry] = []
        for entry in entries:
            fields = machine.get(self.line_turn(entry.line_index), {})
            result.append(self.effective_entry(entry, fields))
        for key, corr in self.human.items():
            if key in METADATA_KEYS or not corr.get("is_sidecar_addition"):
                continue
            result.append(_addition(key, corr))
        doc = RecordingDocument(
            session_id=self.recording_id,
            source_sha256=source_sha,
            revision=self.human_revision,
            entries=result,
            entry_voice_overrides=self.entry_voice_overrides,
            voice_evidence={
                "display_segments": display_segments_of(self.source_bytes().decode()),
                "sidecars": {},
                "segment_map_present": False,
            },
        )
        apply_projection(doc)
        return doc

    def effective_entry(self, entry: RecordingEntry, fields: dict) -> RecordingEntry:
        """One source entry with machine fields under protected human fields."""
        corr = self.human.get(entry.entry_id)
        blocked = self.protected.get(entry.entry_id, set())
        text, deleted = entry.text, entry.is_deleted
        speaker, touched = entry.speaker, False
        if "text" in fields and "text" not in blocked:
            text, touched = fields["text"], True
        if "visible" in fields and "visible" not in blocked:
            deleted, touched = not fields["visible"], True
        if "speaker" in fields and "speaker" not in blocked:
            speaker = fields["speaker"]
        if corr is not None:
            if "text" in blocked or "text" not in fields:
                text = corr["text"]
            if "visible" in blocked or "visible" not in fields:
                deleted = bool(corr["is_deleted"])
            touched = True
        return replace(
            entry, text=text, is_deleted=deleted, speaker=speaker, is_modified=touched
        )

    def human_view(self, turn_id: str) -> tuple[frozenset, str | None, int]:
        """Protected human fields, human speaker override and revision for a turn."""
        entry_id = None
        if turn_id in self._line_digests:
            entry_id = self.projection_index().entry_for_line(self._turn_lines[turn_id])
        speaker = (self.entry_voice_overrides.get(entry_id) or {}).get("name")
        return (
            frozenset(self.protected.get(entry_id, ())),
            speaker,
            self.human_revision,
        )

    def project(self) -> dict:
        """The single canonical projection, via the shared pure API."""
        return project_recording_document(self.materialize())

    def checkpoint(self) -> dict:
        """Bounded durable live state; bytes stay in transcript.jsonl."""
        return {
            "schema": LIVE_SCHEMA,
            "recording_id": self.recording_id,
            "generation": self.generation,
            "count": self.count,
            "prefix_digest": self.prefix_digest,
            "turn_ids": list(self._turn_ids),
            "machine": self.machine.to_state(),
        }

    @classmethod
    def restore(
        cls, checkpoint: object, source: bytes, *, read_only_reason: str | None = None
    ) -> LiveRecording:
        """Replay checkpoint plus deltas against the exact durable prefix."""
        if (
            not isinstance(checkpoint, dict)
            or checkpoint.get("schema") != LIVE_SCHEMA
            or not isinstance(checkpoint.get("turn_ids"), list)
        ):
            raise DocumentCorruptError("invalid live checkpoint")
        live = cls(
            checkpoint["recording_id"],
            checkpoint["generation"],
            read_only_reason=read_only_reason,
            machine=MachineStream.replay(
                checkpoint.get("machine"), recording_id=checkpoint["recording_id"]
            ),
        )
        lines = source.splitlines(keepends=True)
        ids = checkpoint["turn_ids"]
        if len(lines) != len(ids) or len(lines) != checkpoint["count"]:
            raise TruncatedTailError("live checkpoint count differs from bytes")
        for turn_id, data in zip(ids, lines, strict=True):
            if not data.endswith(b"\n"):
                raise TruncatedTailError("live prefix ends in a partial line")
            if turn_id in live._line_digests:
                raise ChangedPrefixError("duplicate live turn identity")
            live._lines.append(data)
            live._turn_ids.append(turn_id)
            live._turn_lines[turn_id] = len(live._turn_ids) - 1
            live._line_digests[turn_id] = compute_digest(data)
            live._hash.update(data)
            live._size += len(data)
        if live.prefix_digest != checkpoint["prefix_digest"]:
            raise ChangedPrefixError("live prefix digest mismatch")
        return live


def _addition(key: str, corr: dict) -> RecordingEntry:
    """Mirror the store's sidecar-note materialization for parity."""
    return RecordingEntry(
        entry_id=key,
        line_index=-1,
        source_digest="",
        entry_type=str(corr.get("entry_type", "note")),
        source=str(corr.get("source", "sidecar")),
        elapsed=float(corr.get("elapsed", 0.0)),
        timestamp=str(corr.get("timestamp", "")),
        text=str(corr.get("text", "")),
        original_text=str(corr.get("original_text", "")),
        speaker=str(corr["speaker"]) if corr.get("speaker") is not None else None,
        annotation_id=(
            str(corr["annotation_id"])
            if corr.get("annotation_id") is not None
            else None
        ),
        tag=str(corr["tag"]) if corr.get("tag") is not None else None,
        is_modified=True,
        is_deleted=bool(corr.get("is_deleted", False)),
        is_sidecar_addition=True,
    )
