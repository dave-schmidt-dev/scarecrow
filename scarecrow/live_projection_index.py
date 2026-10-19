"""Incremental mirror of the canonical live projection.

``LiveRecording.project()`` re-parses and re-projects the whole live prefix, so
calling it per event made a recording's live path O(n^2). The publisher needs
only each changed entry's effective value and the projection digest, so this
index keeps both current as turns append and machine fields change: one parse
and one single-entry projection per event, with no per-line Python work.

The full projection stays the single source of truth. A rebuild runs it and
checks that the index reproduces its digest; anything the index cannot extend
exactly (annotation history, human state, tail recovery, duplicate ids) drops
the index and the next read rebuilds it from the full projection.

The transcript and annotation digests keep strided hash states, so an append
hashes only the tail. The visibility and display-segment digests are hashes of
``sort_keys`` objects whose new keys land mid-object, so each event still
hashes those cached members once in C (under 100 bytes per line); see
``tests/test_live_projection_index.py`` for the bound.
"""

from __future__ import annotations

import bisect
import hashlib
import json
from dataclasses import replace

from .annotations import DELETE_EVENT, UPDATE_EVENT
from .recording_document import RecordingDocument, compute_entry_digest
from .recording_document_io import display_segments_of, parse_source_entries
from .recording_document_projection import (
    apply_projection,
    project_recording_document,
)

# Events that rewrite earlier entries through annotation history.
_REBUILD_TYPES = frozenset({"note", UPDATE_EVENT, DELETE_EVENT})
# Machine fields that reach an entry's effective value (see materialize).
ENTRY_FIELDS = frozenset({"text", "visible", "speaker"})
_EMPTY_EVIDENCE = {"display_segments": {}, "sidecars": {}, "segment_map_present": False}


def _fragment(value: object) -> str:
    """The exact bytes ``compute_entry_digest`` serializes for a nested value."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _SortedObject:
    """Member fragments of a ``sort_keys`` JSON object, kept in key order."""

    def __init__(self) -> None:
        self.keys: list[str] = []
        self.members: list[str] = []

    def set(self, key: str, value: object) -> None:
        member = f"{json.dumps(key)}:{json.dumps(value)}"
        at = bisect.bisect_left(self.keys, key)
        if at < len(self.keys) and self.keys[at] == key:
            self.members[at] = member
        else:
            self.keys.insert(at, key)
            self.members.insert(at, member)

    def body(self) -> str:
        return ",".join(self.members)


class _Lane:
    """Entry fragments of one filtered ``{"entries": [...]}`` list, in order.

    Each slot holds an entry's fragment, or nothing when the entry is filtered
    out. Hash states are kept every ``STRIDE`` source slots, so a digest after
    an append or a change near the tail hashes only the last few fragments.
    """

    STRIDE = 32

    def __init__(self) -> None:
        self.source: list[bytes] = []
        self.additions: list[bytes] = []
        start = hashlib.sha256(b'{"entries":[')
        # marks[j]: (state after source[: STRIDE * j], whether any slot was fed)
        self._marks: list[tuple[object, bool]] = [(start, False)]

    def set(self, at: int, fragment: bytes) -> None:
        """Replace (or, at the end, append) one source slot."""
        if at == len(self.source):
            self.source.append(fragment)
        else:
            self.source[at] = fragment
        del self._marks[at // self.STRIDE + 1 :]

    @staticmethod
    def _feed(state, seen: bool, slots) -> bool:
        for fragment in slots:
            if fragment:
                if seen:
                    state.update(b",")
                state.update(fragment)
                seen = True
        return seen

    def digest(self) -> str:
        stride, marks = self.STRIDE, self._marks
        while stride * len(marks) <= len(self.source):
            begin = stride * (len(marks) - 1)
            state, seen = marks[-1]
            state = state.copy()
            seen = self._feed(state, seen, self.source[begin : begin + stride])
            marks.append((state, seen))
        state, seen = marks[-1]
        state = state.copy()
        seen = self._feed(state, seen, self.source[stride * (len(marks) - 1) :])
        self._feed(state, seen, self.additions)
        state.update(b"]}")
        return state.hexdigest()


class LiveProjectionIndex:
    """Effective entries and projection digest of one ``LiveRecording``."""

    def __init__(self, live) -> None:
        self._live = live
        projection = live.project()
        _, entries = parse_source_entries(live.source_bytes())
        values = projection["entries"]
        ids = [v["entry_id"] for v in values]
        # Duplicate ids collapse differently across the projection's lists and
        # dicts; such a document is served by full rebuilds only.
        self.static = len(set(ids)) != len(ids)
        self.revision = projection["revision"]
        self._values = dict(zip(ids, values, strict=True))
        self._source_entries = {e.entry_id: e for e in entries}
        self._line_entry = {e.line_index: e.entry_id for e in entries}
        self._source_pos = {eid: i for i, eid in enumerate(ids[: len(entries)])}
        self._addition_pos = {eid: i for i, eid in enumerate(ids[len(entries) :])}
        self._transcript, self._notes = _Lane(), _Lane()
        self._visibility = _SortedObject()
        for eid in ids:
            transcript, note = self._slots(self._values[eid])
            if eid in self._source_pos:
                self._transcript.set(self._source_pos[eid], transcript)
                self._notes.set(self._source_pos[eid], note)
            else:
                self._transcript.additions.append(transcript)
                self._notes.additions.append(note)
            self._visibility.set(eid, not self._values[eid]["is_deleted"])
        segments = display_segments_of(live.source_bytes().decode())
        self._segments = _SortedObject()
        for key in sorted(segments):
            self._segments.set(key, segments[key])
        # The newest boundary's own digest carries the current segment number.
        self._segment = max(segments.values(), default=1)
        self._constants = {
            k: projection[k]
            for k in (
                "checkpoint_digest",
                "mapping_digest",
                "participant_metadata_digest",
            )
            if k in projection
        }
        self._digest: str | None = None
        self._changed: set[str] = set()
        self._rebuilt = True
        if self.projection_digest() != projection["projection_digest"]:
            self.static = True
            self._digest = projection["projection_digest"]

    # -- reads -----------------------------------------------------------

    def entry_for_line(self, line_index: int) -> str | None:
        """Entry id anchored at a source line, if that line produced one."""
        return self._line_entry.get(line_index)

    def value(self, entry_id: str) -> dict | None:
        return self._values.get(entry_id)

    def entry_ids(self) -> list[str]:
        """Every entry id in projection order."""
        return [*self._source_pos, *self._addition_pos]

    def position(self, entry_id: str) -> int:
        if entry_id in self._source_pos:
            return self._source_pos[entry_id]
        return len(self._source_pos) + self._addition_pos[entry_id]

    def drain(self) -> tuple[set[str], bool]:
        """Ids changed since the last drain, and whether the index was rebuilt."""
        changed, rebuilt = self._changed, self._rebuilt
        self._changed, self._rebuilt = set(), False
        return changed, rebuilt

    def projection_digest(self) -> str:
        """Equal to ``live.project()["projection_digest"]``."""
        if self._digest is None:
            evidence = (
                '{"display_segments":{'
                + self._segments.body()
                + '},"segment_map_present":false,"sidecars":{}}'
            )
            digests = {
                "source_digest": self._live.prefix_digest,
                "voice_evidence_digest": _sha(evidence),
                "effective_transcript_digest": self._transcript.digest(),
                "annotations_digest": self._notes.digest(),
                "visibility_digest": _sha("{" + self._visibility.body() + "}"),
                **self._constants,
            }
            input_digest = compute_entry_digest(
                {k: v for k, v in digests.items() if k != "checkpoint_digest"}
            )
            # A live document never carries a summary selection.
            self._digest = compute_entry_digest(
                {
                    "recording_id": self._live.recording_id,
                    "revision": self.revision,
                    "input_digest": input_digest,
                    "selected_summary": {},
                }
            )
        return self._digest

    # -- incremental updates (False: drop the index and rebuild) ----------

    def append(self, line_index: int, data: bytes) -> bool:
        """Extend the index with the line just accepted at ``line_index``."""
        if self.static:
            return False
        self._digest = None
        if not data.strip():
            return True
        event = json.loads(data)
        kind = event.get("type")
        if kind in _REBUILD_TYPES:
            return False
        if kind == "segment_boundary":
            self._segment += 1
        self._segments.set(compute_entry_digest(event), self._segment)
        if kind != "transcript":
            return True
        _, parsed = parse_source_entries(data)
        entry_id = f"line_{line_index}"
        if parsed[0].entry_id != "line_0" or entry_id in self._values:
            return False
        entry = replace(parsed[0], entry_id=entry_id, line_index=line_index)
        self._source_entries[entry_id] = entry
        self._line_entry[line_index] = entry_id
        self._source_pos[entry_id] = len(self._source_pos)
        self._store(entry_id, self._project(entry))
        return True

    def refresh(self, turn_id: str, fields: dict) -> bool:
        """Re-project the entry whose machine fields just changed."""
        if self.static:
            return False
        if not fields.keys() & ENTRY_FIELDS:
            return True
        entry_id = self._line_entry.get(self._live.turn_line(turn_id))
        if entry_id is None:
            return True
        value = self._project(self._source_entries[entry_id])
        if value != self._values[entry_id]:
            self._digest = None
            self._store(entry_id, value)
        return True

    def _project(self, entry) -> dict:
        """One entry through the same merge and double projection as a rebuild."""
        live = self._live
        fields = live.machine.fields(live.line_turn(entry.line_index))
        merged = live.effective_entry(entry, fields)
        override = live.entry_voice_overrides.get(entry.entry_id)
        doc = RecordingDocument(
            session_id=live.recording_id,
            source_sha256="",
            revision=live.human_revision,
            entries=[merged],
            entry_voice_overrides={entry.entry_id: override} if override else {},
            voice_evidence=_EMPTY_EVIDENCE,
        )
        apply_projection(doc)
        return project_recording_document(doc)["entries"][0]

    def _store(self, entry_id: str, value: dict) -> None:
        self._values[entry_id] = value
        at = self._source_pos[entry_id]
        transcript, note = self._slots(value)
        self._transcript.set(at, transcript)
        self._notes.set(at, note)
        self._visibility.set(entry_id, not value["is_deleted"])
        self._changed.add(entry_id)

    @staticmethod
    def _slots(value: dict) -> tuple[bytes, bytes]:
        """(transcript, annotation) list fragments of one entry value."""
        if value["is_deleted"]:
            return b"", b""
        fragment = _fragment(value).encode()
        if value["entry_type"] == "transcript":
            return fragment, b""
        if value["entry_type"] == "note":
            return b"", fragment
        return b"", b""
