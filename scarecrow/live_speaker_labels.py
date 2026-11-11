"""Live speaker label journal, pure fold, and snapshot generation.

This module owns the durable journal of speaker editing operations, the pure
reconciliation fold, and bounded snapshot payload serialization for live
recording sessions.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from pathlib import Path

from scarecrow.atomic_io import full_fsync

from . import live_speaker_journal_view as journal_view
from .live_source_entries import current_source_entries as current_source_entries
from .live_speaker_fold import _SOURCE_NAMES as _SOURCE_NAMES
from .live_speaker_fold import LiveSpeakerState as LiveSpeakerState
from .live_speaker_fold import default_speaker_id as default_speaker_id
from .live_speaker_fold import fold as fold
from .live_speaker_journal_reads import read_journal
from .live_speaker_metadata_ops import OP_KEYS as METADATA_OP_KEYS
from .live_speaker_metadata_ops import snapshot as snapshot
from .live_speaker_metadata_ops import validate_metadata_op
from .live_speaker_names import (
    named_speaker,
    reuse_named_detection,
    validate_name_transition,
)
from .live_speaker_roster import (
    ROSTER_OPS,
    check_admission,
    is_open_source_detection,
    referenced_ids,
    validate_roster_fields,
)
from .live_speaker_split import validate_at_words
from .recording_document import RecordingDocumentError
from .session_layout import SPEAKER_OPS

JOURNAL_FILENAME = SPEAKER_OPS.name
MAX_NAME_LENGTH, MAX_ID_LENGTH = 80, 128
_OP_KEYS = {
    "detect": {
        "op",
        "op_id",
        "ts",
        "entry_id",
        "speaker_id",
        "name",
        "confidence",
        "provisional",
        "promotion",
        "cluster",
        "open_source",
    },
    "label": {"op", "op_id", "ts", "speaker_id", "name"},
    "assign": {"op", "op_id", "ts", "entry_id", "speaker_id", "scope"},
    "merge": {"op", "op_id", "ts", "from_speaker_id", "into_speaker_id"},
    "split": {"op", "op_id", "ts", "entry_id", "at_words"},
    "unsplit": {"op", "op_id", "ts", "entry_id"},
    "undo": {"op", "op_id", "ts", "target_op_id"},
    "snapshot": {"op", "op_id", "ts"},
    "roster": {"op", "op_id", "ts", "members"},
    "bind": {"op", "op_id", "ts", "source", "cluster", "member", "by", "entry_id"},
    "exclude": {"op", "op_id", "ts", "entry_id"},
}

_OP_KEYS["participant_metadata"] = METADATA_OP_KEYS


def _check_str(
    val: object, name: str, max_len: int = MAX_ID_LENGTH, forbid: str | None = None
) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name} must be a non-empty string")
    text = val.strip()
    if len(text) > max_len or (forbid and forbid in text.upper()):
        raise ValueError(f"{name} exceeds limit or contains forbidden pattern")
    return text


def validate_op(op: Mapping[str, object]) -> dict[str, object]:
    """Validate one journal op strictly according to defined schemas."""
    if not isinstance(op, Mapping):
        raise ValueError("operation must be a mapping")
    raw_op = op.get("op")
    if not isinstance(raw_op, str) or raw_op not in _OP_KEYS:
        raise ValueError(f"invalid operation type: {raw_op!r}")
    if any(k not in _OP_KEYS[raw_op] for k in op):
        raise ValueError(f"unexpected field for op {raw_op!r}")

    res: dict[str, object] = {"op": raw_op}
    if "op_id" in op:
        res["op_id"] = _check_str(op["op_id"], "op_id")
    if "ts" in op:
        ts = op["ts"]
        if isinstance(ts, bool) or not isinstance(ts, (int, float)):
            raise ValueError("ts must be a finite numeric timestamp")
        if not math.isfinite(ts):
            raise ValueError("ts must be a finite numeric timestamp")
        res["ts"] = float(ts)

    if raw_op in {"detect", "assign"}:
        res["entry_id"] = _check_str(op.get("entry_id"), "entry_id")
    elif raw_op in {"split", "unsplit"}:
        res["entry_id"] = _check_str(op.get("entry_id"), "entry_id", forbid="~")
    if raw_op == "split":
        res["at_words"] = validate_at_words(op.get("at_words"))
    if raw_op in {"detect", "label", "assign"}:
        res["speaker_id"] = _check_str(
            op.get("speaker_id"), "speaker_id", forbid="SPEAKER_"
        )
    if raw_op == "detect":
        c = op.get("confidence")
        valid_c = not isinstance(c, bool) and isinstance(c, (int, float))
        if not valid_c or not (0.0 <= float(c) <= 1.0):
            raise ValueError("confidence must be a float between 0.0 and 1.0")
        res["confidence"] = float(c)
        if "name" in op:
            res["name"] = _check_str(op["name"], "name", MAX_NAME_LENGTH)
        for flag in ("provisional", "promotion", "open_source"):
            if flag in op:
                if type(op[flag]) is not bool:
                    raise ValueError(f"{flag} must be a boolean")
                res[flag] = op[flag]
        if "cluster" in op:
            res["cluster"] = _check_str(op["cluster"], "cluster")
    elif raw_op == "label":
        res["name"] = _check_str(op.get("name"), "name", MAX_NAME_LENGTH)
    elif raw_op == "assign":
        if op.get("scope") not in {"turn", "following"}:
            raise ValueError("assign scope must be 'turn' or 'following'")
        res["scope"] = op["scope"]
    elif raw_op == "merge":
        f_id = _check_str(
            op.get("from_speaker_id"), "from_speaker_id", forbid="SPEAKER_"
        )
        i_id = _check_str(
            op.get("into_speaker_id"), "into_speaker_id", forbid="SPEAKER_"
        )
        if f_id == i_id:
            raise ValueError("cannot merge a speaker into itself")
        res["from_speaker_id"], res["into_speaker_id"] = f_id, i_id
    elif raw_op == "undo":
        res["target_op_id"] = _check_str(op.get("target_op_id"), "target_op_id")
    elif raw_op == "participant_metadata":
        validate_metadata_op(op, res)
    elif raw_op in ROSTER_OPS:
        validate_roster_fields(raw_op, op, res)
    return res


@contextlib.contextmanager
def journal_transaction(session_dir: Path | str):
    """Serialize every writer across threads/processes on the existing journal."""
    path = SPEAKER_OPS.at(Path(session_dir))
    with open(path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield handle
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def validate_current(op, ops, entries, *, session_dir=None):
    """Admit an operation against the freshly folded journal without writing.

    With ``session_dir`` the fold comes from that session's journal view,
    resumed instead of refolded while only lines and detections were added.
    """
    from .live_speaker_changes import canonicalizer

    entry = op.get("entry_id")
    if session_dir is None:
        state = fold(ops, entries)
        canon = canonicalizer(ops)
        is_line = entry in {str(e[0]) for e in entries}
    else:
        with journal_view.locked():
            view = journal_view.journal_view(session_dir, ops)
            state = view.state(entries)
            canon = view.canon
            is_line = view.knows_entry(entry)
    known = set(state.speakers)
    if entry is not None and not is_line and entry not in state.assignments:
        raise ValueError(f"unknown entry_id: {entry}")
    kind = op["op"]
    check_admission(op, state, ops)
    if kind in {"label", "assign"}:
        target = op["speaker_id"]
        if target not in known or canon(target) != target:
            raise ValueError("speaker target is unknown or no longer canonical")
        if kind == "label" and state.speakers[target].get("provisional") is True:
            raise ValueError("provisional speakers cannot be renamed globally")
        if kind == "label":
            existing = named_speaker(state, op["name"], excluding=target)
            if existing is not None:
                raise ValueError(
                    f"{state.speakers[existing]['name']} already exists. "
                    "Assign this turn to the existing speaker instead."
                )
    elif kind == "merge":
        source, target = op["from_speaker_id"], op["into_speaker_id"]
        if (
            source not in known
            or target not in known
            or canon(source) != source
            or canon(target) != target
            or source == target
            or source not in state.assignments.values()
        ):
            raise ValueError("merge requires two current distinct canonical speakers")
        if any(
            state.speakers[sid].get("provisional") is True for sid in (source, target)
        ):
            raise ValueError("provisional speakers cannot be merged globally")
    elif kind == "split":
        if entry in state.splits:
            raise ValueError("entry is already split")
        projected = fold([*ops, op], entries)
        if entry not in projected.splits:
            raise ValueError("entry is protected from automatic splitting")
    elif kind == "unsplit" and entry not in state.splits:
        raise ValueError("entry is not currently split")
    elif kind == "undo":
        if not any(o.get("op_id") == op["target_op_id"] for o in ops):
            raise ValueError("undo target is unknown")
        future = (
            journal_view.session_fold(session_dir, [*ops, op], entries)
            if session_dir is not None
            else fold([*ops, op], entries)
        )
        validate_name_transition(state, future)
    elif kind == "detect":
        if canon(op["speaker_id"]) != op["speaker_id"]:
            raise ValueError("detection target is no longer canonical")
        # Automatic evidence cannot mutate a human protected entry; fold remains
        # the authority for legitimate historical ops, not admission shortcuts.
    return state


def _append_context(session_dir, entries):
    """Load the journal's authoritative entry context once for a write."""
    ops, _ = read_ops(session_dir)
    return (ops, *_source_context(session_dir, entries))


def _source_context(session_dir, entries):
    """The speaker entries and source words a write validates against."""
    source_path = Path(session_dir) / "transcript.jsonl"
    source_entries = None
    if source_path.exists() or source_path.is_symlink():
        source_entries = current_source_entries(session_dir)
        entries = speaker_entries(source_entries)
    elif entries is None:
        entries = []
    return entries, source_entries


def _prepare_append_op(
    raw,
    projected,
    entries,
    source_entries,
    *,
    create_new_assign=False,
    ts=None,
    session_dir=None,
):
    """Normalize and admit an op against projected journal and source words."""
    assigned = {
        **raw,
        "op_id": uuid.uuid4().hex,
        "ts": time.time() if ts is None else ts,
    }
    item = validate_op(assigned)
    if item["op"] == "split" and source_entries is not None:
        current = next(
            (entry for entry in source_entries if entry.entry_id == item["entry_id"]),
            None,
        )
        boundaries = item["at_words"]
        if current is None or not current.words or boundaries[-1] >= len(current.words):
            raise ValueError("split indexes require current word membership")
    if create_new_assign:
        probe = {
            "op": "detect",
            "entry_id": item["entry_id"],
            "speaker_id": item["speaker_id"],
            "confidence": 0.0,
        }
        validate_current(item, [*projected, probe], entries, session_dir=session_dir)
    else:
        state = validate_current(item, projected, entries, session_dir=session_dir)
        if item["op"] == "detect" and item.get("name"):
            facts = journal_view.journal_facts(session_dir, projected)
            human_targets = {
                facts.canon(str(op["speaker_id"]))
                for op in facts.human
                if op.get("op") == "assign"
            }
            reuse_named_detection(item, state, human_targets)
    return item


def _write_ops(transaction, operations):
    """Write a fully validated operation sequence as one durable append."""
    transaction.write(
        "".join(
            json.dumps(item, separators=(",", ":"), ensure_ascii=False) + "\n"
            for item in operations
        )
    )
    transaction.flush()
    # Human ops and per-turn detections are rare enough for a drive-cache flush.
    full_fsync(transaction.fileno())


def append_op(
    session_dir: Path | str,
    op: Mapping[str, object],
    *,
    entries=None,
    create_new: bool = False,
    name: str | None = None,
    transaction=None,
) -> dict[str, object]:
    """Atomically reread, allocate, validate and append a normalized journal op.

    ``name`` labels the speaker a create-new ``assign`` introduces. Both ops are
    validated before either is written and go out in one write and fsync, so a
    refused name or an unreadable source leaves neither. The label carries the
    assign's ``ts``, which is how the fold tells this pair (undone together)
    from a later separate rename. Only a crash mid-write could keep the assign
    alone (``read_ops`` skips a torn label line).
    """
    if transaction is None:
        with journal_transaction(session_dir) as handle:
            return append_op(
                session_dir,
                op,
                entries=entries,
                create_new=create_new,
                name=name,
                transaction=handle,
            )
    ops, entries, source_entries = _append_context(session_dir, entries)
    assigned = {**op}
    if create_new:
        facts = journal_view.journal_facts(session_dir, ops)
        members = list(facts.members)
        if members and not is_open_source_detection(assigned, members, dict(entries)):
            raise ValueError("create_new is not allowed while a roster is active")
        if assigned.get("op") not in {"assign", "detect"} or "speaker_id" in assigned:
            raise ValueError(
                "create-new requires assign/detect without an existing target"
            )
        assigned["speaker_id"] = facts.next_speaker_id
    validated = _prepare_append_op(
        assigned,
        ops,
        entries,
        source_entries,
        create_new_assign=create_new and assigned.get("op") == "assign",
        session_dir=session_dir,
    )
    written = [validated]
    if name is not None:
        if not create_new or validated["op"] != "assign":
            raise ValueError("name is supported only when assigning a new speaker")
        label = _prepare_append_op(
            {"op": "label", "speaker_id": validated["speaker_id"], "name": name},
            [*ops, validated],
            entries,
            source_entries,
            ts=validated["ts"],
            session_dir=session_dir,
        )
        written.append(label)
    _write_ops(transaction, written)
    return validated


def append_ops(
    session_dir: Path | str,
    operations: Sequence[Mapping[str, object]],
    *,
    entries=None,
    transaction=None,
) -> list[dict[str, object]]:
    """Validate a dependent operation batch and append it in one journal write."""
    operations = list(operations)
    if not operations:
        return []
    if transaction is None:
        with journal_transaction(session_dir) as handle:
            return append_ops(
                session_dir, operations, entries=entries, transaction=handle
            )
    ops, entries, source_entries = _append_context(session_dir, entries)
    projected, validated = list(ops), []
    for raw in operations:
        item = _prepare_append_op(
            raw, projected, entries, source_entries, session_dir=session_dir
        )
        projected.append(item)
        validated.append(item)
    _write_ops(transaction, validated)
    return validated


def append_backfill(
    session_dir: Path | str,
    operations: Sequence[Mapping[str, object]],
    *,
    entries=None,
    transaction,
) -> list[dict[str, object] | Exception]:
    """Admit independent backfill ops one by one and append them in one write.

    Each op rereads the source words, so a document rejection skips only that
    op, and a refused op (ValueError) is left out of what later ops see: the
    same outcome as one ``append_op`` each, with one write and fsync in place of
    one per op. Each reread is a cache hit while the transcript is unchanged,
    and each admission resumes the previous op's fold, so k ops cost O(k)
    rather than k full folds. Returns, per op, the written op or the error
    that skipped it.
    """
    if not operations:
        return []
    projected = read_ops(session_dir)[0]
    results: list[dict[str, object] | Exception] = []
    for raw in operations:
        try:
            item_entries, source_entries = _source_context(session_dir, entries)
            item = _prepare_append_op(
                raw, projected, item_entries, source_entries, session_dir=session_dir
            )
        except (RecordingDocumentError, ValueError) as exc:
            results.append(exc)
            continue
        projected.append(item)
        results.append(item)
    written = [item for item in results if isinstance(item, dict)]
    if written:
        _write_ops(transaction, written)
    return results


def read_ops(session_dir: Path | str) -> tuple[list[dict[str, object]], int]:
    """Read all valid ops from the session journal, parsing only appended lines."""
    return read_journal(SPEAKER_OPS.at(Path(session_dir)), validate_op)


def next_speaker_id(ops: Sequence[Mapping[str, object]]) -> str:
    """Allocate the next opaque live speaker id ls:<n>."""
    max_n, pattern = 0, re.compile(r"^ls:(\d+)$")
    for op in ops:
        for val in referenced_ids(op):
            if m := pattern.match(val):
                max_n = max(max_n, int(m.group(1)))
    return f"ls:{max_n + 1}"


def _project(entries: Sequence[object], note: str | None = None):
    """Spoken ``(entry_id, source)`` pairs and the last SPEAKERS note text."""
    pairs = []
    for e in entries:
        kind = getattr(e, "entry_type", "transcript")
        if kind == "transcript":
            pairs.append((str(e.entry_id), str(getattr(e, "source", "mic"))))
        elif kind == "note" and getattr(e, "tag", None) == "SPEAKERS":
            note = e.text
    return pairs, note


# Source tuple -> (pairs, note), keyed by the tuple's first entry.
_PROJECTED: OrderedDict[int, tuple] = OrderedDict()
_PROJECTED_LOCK = threading.Lock()


def _projection(entries: Sequence[object]):
    """``_project`` of a source tuple, extending the previous one it grew from.

    ``current_source_entries`` returns a grown transcript as a longer tuple of
    the same entry objects, so only the new entries are projected (and the
    pair objects stay shared across reads).
    """
    if not isinstance(entries, tuple) or not entries:
        return _project(entries)
    with _PROJECTED_LOCK:
        key = id(entries[0])
        hit = _PROJECTED.pop(key, None)
        if (
            hit is not None
            and hit[0][0] is entries[0]
            and len(entries) >= len(hit[0])
            and entries[len(hit[0]) - 1] is hit[0][-1]
        ):
            more, note = _project(entries[len(hit[0]) :], hit[2])
            pairs = hit[1] + more
        else:
            pairs, note = _project(entries)
        _PROJECTED[key] = (entries, pairs, note)
        while len(_PROJECTED) > 4:
            _PROJECTED.popitem(last=False)
        return pairs, note


def speaker_entries(entries: Sequence[object]) -> list[tuple[str, str]]:
    """``(entry_id, source)`` for spoken entries only.

    Notes and other annotations have no speaker; folding them would add a
    default speaker the transcript never shows.
    """
    return list(_projection(entries)[0])


def last_speakers_note(entries: Sequence[object]) -> str | None:
    """Text of the last ``SPEAKERS`` note among ``entries``, if any."""
    return _projection(entries)[1]
