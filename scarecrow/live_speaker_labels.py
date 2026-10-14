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
import os
import re
import stat
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .live_speaker_roster import (
    ROSTER_OPS,
    active_members,
    check_admission,
    current_members,
    excluded_entries,
    fold_roster,
    human_bind_seed_entries,
    is_open_source_detection,
    referenced_ids,
    validate_roster_fields,
)
from .live_speaker_split import sub_entry_ids, validate_at_words

JOURNAL_FILENAME = "speaker_ops.jsonl"
MAX_NAME_LENGTH, MAX_ID_LENGTH = 80, 128
_SOURCE_NAMES = {"ls:mic": "Mic speaker", "ls:sys": "System speaker"}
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


@dataclass(frozen=True, slots=True)
class LiveSpeakerState:
    """Pure folded state of live speaker labels and assignments."""

    speakers: dict[str, dict[str, object]]
    assignments: dict[str, str]
    notices: int = 0
    splits: dict[str, tuple[int, ...]] = field(default_factory=dict)
    # Closed-set roster (empty tuple = open-set): members in roster order with
    # ``color_index``, the per-source fallback member ids, and the entries whose
    # speaker is human provenance (roster mode only; see live_speaker_roster).
    roster: tuple[dict[str, object], ...] = ()
    roster_prior: dict[str, str] = field(default_factory=dict)
    human_entries: frozenset[str] = frozenset()
    excluded: tuple[str, ...] = ()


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
    elif raw_op in ROSTER_OPS:
        validate_roster_fields(raw_op, op, res)
    return res


@contextlib.contextmanager
def journal_transaction(session_dir: Path | str):
    """Serialize every writer across threads/processes on the existing journal."""
    path = Path(session_dir) / JOURNAL_FILENAME
    with open(path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield handle
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


_SOURCE_CACHE = OrderedDict()
_SOURCE_CACHE_LOCK = threading.RLock()


def current_source_entries(session_dir):
    """Reuse a regular source identity; retry only a concurrently changed read.

    Journal callers hold their transaction throughout validation and append.
    Two cached sessions bound retained parses; errors always evict the identity.
    """
    from .recording_document import DocumentValidationError
    from .recording_document_io import load_source_entries

    path = Path(session_dir) / "transcript.jsonl"
    key = str(path.absolute())

    def identity(value):
        return (
            value.st_dev,
            value.st_ino,
            value.st_size,
            value.st_mtime_ns,
            value.st_ctime_ns,
        )

    with _SOURCE_CACHE_LOCK:
        for attempt in range(3):
            directory = descriptor = None
            try:
                directory = os.open(
                    path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                )
                descriptor = os.open(
                    path.name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory,
                )
                before = os.fstat(descriptor)
                if not stat.S_ISREG(before.st_mode):
                    raise DocumentValidationError("source must be a regular file")
                source_id = identity(before)
                cached = _SOURCE_CACHE.get(key)
                if cached is not None and cached[0] == source_id:
                    entries = cached[1]
                else:
                    _SOURCE_CACHE.pop(key, None)
                    entries = tuple(load_source_entries(Path(session_dir))[1])
                after = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                if (
                    not stat.S_ISREG(after.st_mode)
                    or identity(after) != source_id
                    or identity(os.fstat(descriptor)) != source_id
                ):
                    raise DocumentValidationError("artifact changed during read")
                _SOURCE_CACHE[key] = (source_id, entries)
                _SOURCE_CACHE.move_to_end(key)
                while len(_SOURCE_CACHE) > 2:
                    _SOURCE_CACHE.popitem(last=False)
                return entries
            except DocumentValidationError as exc:
                _SOURCE_CACHE.pop(key, None)
                if str(exc) != "artifact changed during read" or attempt == 2:
                    raise
            except OSError as exc:
                _SOURCE_CACHE.pop(key, None)
                raise DocumentValidationError(
                    "source regular-file identity unavailable"
                ) from exc
            except Exception:
                _SOURCE_CACHE.pop(key, None)
                raise
            finally:
                if descriptor is not None:
                    os.close(descriptor)
                if directory is not None:
                    os.close(directory)


def validate_current(op, ops, entries):
    """Admit an operation against the freshly folded journal without writing."""
    from .live_speaker_changes import canonicalizer

    state = fold(ops, entries)
    known = set(state.speakers)
    canon = canonicalizer(ops)
    entry = op.get("entry_id")
    parents = {str(e[0]) for e in entries}
    if entry is not None and entry not in parents and entry not in state.assignments:
        raise ValueError(f"unknown entry_id: {entry}")
    kind = op["op"]
    check_admission(op, state, ops)
    if kind in {"label", "assign"}:
        target = op["speaker_id"]
        if target not in known or canon(target) != target:
            raise ValueError("speaker target is unknown or no longer canonical")
        if kind == "label" and state.speakers[target].get("provisional") is True:
            raise ValueError("provisional speakers cannot be renamed globally")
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
    elif kind == "detect":
        if canon(op["speaker_id"]) != op["speaker_id"]:
            raise ValueError("detection target is no longer canonical")
        # Automatic evidence cannot mutate a human protected entry; fold remains
        # the authority for legitimate historical ops, not admission shortcuts.
    return state


def _append_context(session_dir, entries):
    """Load the journal's authoritative entry context once for a write."""
    ops, _ = read_ops(session_dir)
    source_path = Path(session_dir) / "transcript.jsonl"
    source_entries = None
    if source_path.exists() or source_path.is_symlink():
        source_entries = current_source_entries(session_dir)
        entries = speaker_entries(source_entries)
    elif entries is None:
        entries = []
    return ops, entries, source_entries


def _prepare_append_op(
    raw, projected, entries, source_entries, *, create_new_assign=False, ts=None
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
        validate_current(item, [*projected, probe], entries)
    else:
        validate_current(item, projected, entries)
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
    os.fsync(transaction.fileno())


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
        members = current_members(ops)
        if members and not is_open_source_detection(assigned, members, dict(entries)):
            raise ValueError("create_new is not allowed while a roster is active")
        if assigned.get("op") not in {"assign", "detect"} or "speaker_id" in assigned:
            raise ValueError(
                "create-new requires assign/detect without an existing target"
            )
        assigned["speaker_id"] = next_speaker_id(ops)
    validated = _prepare_append_op(
        assigned,
        ops,
        entries,
        source_entries,
        create_new_assign=create_new and assigned.get("op") == "assign",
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
        item = _prepare_append_op(raw, projected, entries, source_entries)
        projected.append(item)
        validated.append(item)
    _write_ops(transaction, validated)
    return validated


def read_ops(session_dir: Path | str) -> tuple[list[dict[str, object]], int]:
    """Read all valid ops from the session journal."""
    path = Path(session_dir) / JOURNAL_FILENAME
    if not path.exists():
        return [], 0
    valid_ops, skipped = [], 0
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line)
                    if isinstance(raw, dict):
                        valid_ops.append(validate_op(raw))
                    else:
                        skipped += 1
                except Exception:
                    skipped += 1
    except OSError:
        return [], 0
    return valid_ops, skipped


def default_speaker_id(source: str) -> str:
    """Sticky default speaker id of ``source`` (``ls:mic``, ``ls:sys``)."""
    return f"ls:{source}"


def next_speaker_id(ops: Sequence[Mapping[str, object]]) -> str:
    """Allocate the next opaque live speaker id ls:<n>."""
    max_n, pattern = 0, re.compile(r"^ls:(\d+)$")
    for op in ops:
        for val in referenced_ids(op):
            if m := pattern.match(val):
                max_n = max(max_n, int(m.group(1)))
    return f"ls:{max_n + 1}"


def speaker_entries(entries: Sequence[object]) -> list[tuple[str, str]]:
    """``(entry_id, source)`` for spoken entries only.

    Notes and other annotations have no speaker; folding them would add a
    default speaker the transcript never shows.
    """
    return [
        (str(e.entry_id), str(getattr(e, "source", "mic")))
        for e in entries
        if getattr(e, "entry_type", "transcript") == "transcript"
    ]


def fold(
    ops: Sequence[Mapping[str, object]],
    entries: Sequence[object],
) -> LiveSpeakerState:
    """Pure reconciliation fold of journal ops over transcript entries."""
    entry_list: list[tuple[str, str]] = []
    for it in entries:
        if isinstance(it, (tuple, list)) and len(it) >= 2:
            entry_list.append((str(it[0]), str(it[1])))
        elif hasattr(it, "entry_id"):
            entry_list.append((str(it.entry_id), str(getattr(it, "source", "mic"))))
        elif isinstance(it, Mapping):
            entry_list.append(
                (str(it.get("entry_id", "")), str(it.get("source", "mic")))
            )

    from .live_speaker_changes import canonicalizer, reconciled_ops

    active_ops = reconciled_ops(ops)
    members = active_members(active_ops)
    canon = canonicalizer(active_ops)
    unsplit_parents = {
        str(op.get("entry_id", "")) for op in active_ops if op.get("op") == "unsplit"
    }
    following_parents = {
        str(op.get("entry_id", ""))
        for op in active_ops
        if op.get("op") == "assign" and op.get("scope") == "following"
    }

    human_confirmed: set[str] = set()
    human_labels, detect_names = {}, {}
    for op in active_ops:
        ot = op.get("op")
        if ot == "label":
            sid = canon(str(op["speaker_id"]))
            human_confirmed.add(sid)
            human_labels[sid] = str(op["name"])
        elif ot == "merge":
            i_id = canon(str(op["into_speaker_id"]))
            f_id = canon(str(op["from_speaker_id"]))
            human_confirmed.add(i_id)
            if f_id in human_labels and i_id not in human_labels:
                human_labels[i_id] = human_labels[f_id]
        elif ot == "detect":
            sid, name = canon(str(op["speaker_id"])), op.get("name")
            if isinstance(name, str) and name:
                detect_names[sid] = name

    # One sticky default per source. Its id names the source, so it is stable
    # across folds and never collides with allocated numeric ``ls:<n>`` ids;
    # a human op that names it (rename, merge) keeps addressing the same turns.
    assignments, human_assigned, detected_entries = {}, set(), set()
    for eid, src in entry_list:
        assignments[eid] = canon(default_speaker_id(src))

    entry_src = dict(entry_list)
    human_bind_seeds = (
        human_bind_seed_entries(active_ops, members, entry_src)
        if members
        else frozenset()
    )
    splits: dict[str, tuple[int, ...]] = {}

    def target_ids(eid: str) -> list[str]:
        """Ops naming an effectively split parent apply to every sub-entry."""
        at_words = splits.get(eid)
        return [eid] if at_words is None else sub_entry_ids(eid, at_words)

    def update_sticky(start_eid: str, spk: str, target_src: str) -> None:
        found = False
        for ek, sk in entry_list:
            if ek == start_eid:
                found = True
            elif found and sk == target_src:
                if ek in human_assigned or ek in detected_entries:
                    break
                assignments[ek] = spk

    # Confirmation applies from the human op onward: an earlier detection into a
    # speaker the user later names keeps its turns.
    confirmed_so_far: set[str] = set()
    following_protected: set[str] = set()
    provisional_ids: set[str] = set()
    human_targets: set[str] = set()

    def apply_split(op: Mapping[str, object]) -> None:
        """Expand the parent in place when every split precondition holds."""
        eid = str(op.get("entry_id", ""))
        if eid not in entry_src or eid in splits:
            return
        if eid in unsplit_parents or eid in following_parents:
            return
        if eid in human_assigned or eid in human_bind_seeds:
            return
        cur_spk = assignments.get(eid)
        # As for detections, only a detected line on a named speaker is
        # evidence; a placeholder on a named default can still split.
        if cur_spk is None or (cur_spk in confirmed_so_far and eid in detected_entries):
            return
        raw_words = op.get("at_words")
        if not isinstance(raw_words, (list, tuple)) or not raw_words:
            return
        at_words = tuple(int(w) for w in raw_words)
        sub_ids = sub_entry_ids(eid, at_words)
        src = entry_src[eid]
        index = next(i for i, (ek, _) in enumerate(entry_list) if ek == eid)
        entry_list[index : index + 1] = [(sid, src) for sid in sub_ids]
        was_detected = eid in detected_entries
        detected_entries.discard(eid)
        assignments.pop(eid, None)
        for sid in sub_ids:
            entry_src[sid] = src
            assignments[sid] = cur_spk
            if was_detected:
                detected_entries.add(sid)
        splits[eid] = at_words

    for op in active_ops:
        ot = op.get("op")
        if ot == "label":
            confirmed_so_far.add(canon(str(op["speaker_id"])))
        elif ot == "detect":
            eid = str(op.get("entry_id", ""))
            t_spk = canon(str(op.get("speaker_id", "")))
            promotion = op.get("promotion") is True
            if op.get("provisional") is True:
                # A speaker the user already chose is not a candidate, even when
                # a stabilizing voice adopts it.
                if t_spk not in human_targets:
                    provisional_ids.add(t_spk)
            elif promotion:
                provisional_ids.discard(t_spk)
            for tid in target_ids(eid):
                if tid not in assignments or tid in human_assigned:
                    continue
                if promotion and tid in following_protected:
                    continue
                # A source default or sticky carry-over is only a placeholder, so
                # any detection replaces it, even into a named speaker. A detected
                # turn is evidence: naming its speaker keeps it there.
                if tid not in detected_entries or (
                    assignments[tid] not in confirmed_so_far
                    and (promotion or t_spk not in confirmed_so_far)
                ):
                    assignments[tid] = t_spk
                    detected_entries.add(tid)
                    if not promotion:
                        update_sticky(tid, t_spk, entry_src.get(tid, "mic"))
        elif ot == "assign":
            eid = str(op.get("entry_id", ""))
            t_spk = canon(str(op.get("speaker_id", "")))
            human_targets.add(t_spk)
            for tid in target_ids(eid):
                if tid not in assignments:
                    continue
                old_spk = assignments[tid]
                assignments[tid] = t_spk
                human_assigned.add(tid)
                detected_entries.discard(tid)
                if op.get("scope") == "following":
                    # Later turns follow the correction without being pinned, so a
                    # confident later detection can still change them.
                    found = False
                    for ek, _ in entry_list:
                        if ek == tid:
                            found = True
                        elif (
                            found
                            and ek not in human_assigned
                            and assignments.get(ek) == old_spk
                        ):
                            assignments[ek] = t_spk
                            detected_entries.discard(ek)
                            following_protected.add(ek)
        elif ot == "merge":
            f_spk = canon(str(op.get("from_speaker_id", "")))
            i_spk = canon(str(op.get("into_speaker_id", "")))
            confirmed_so_far.add(i_spk)
            for k, v in list(assignments.items()):
                if v == f_spk:
                    assignments[k] = i_spk
        elif ot == "split":
            apply_split(op)

    final_assignments = {eid: canon(spk) for eid, spk in assignments.items()}
    excluded = excluded_entries(active_ops, splits)
    if members:
        resolved = fold_roster(
            members,
            active_ops,
            entry_list,
            final_assignments,
            {**detect_names, **human_labels},
            canon,
            excluded,
        )
        return LiveSpeakerState(
            speakers=resolved.speakers,
            assignments=resolved.assignments,
            splits=splits,
            roster=resolved.roster,
            roster_prior=resolved.prior,
            human_entries=resolved.human_entries,
            excluded=excluded,
        )
    spk_order: list[str] = []
    candidates = [final_assignments[eid] for eid, _ in entry_list] + [
        canon(str(op[k]))
        for op in active_ops
        for k in ("speaker_id", "into_speaker_id")
        if k in op
    ]
    for sid in candidates:
        # Overflow/unattributed evidence is assignment-only. These IDs are
        # unique per entry and must not become renameable roster identities.
        if (
            not sid.startswith("ls:unknown:") or sid in human_labels
        ) and sid not in spk_order:
            spk_order.append(sid)

    def default_name(sid):
        numeric = re.fullmatch(r"ls:(\d+)", sid)
        # A numbered voice shows its own number, stable through roster removal
        # and merging; source defaults are named for their source, never numbered.
        if numeric:
            return f"Speaker {int(numeric[1])}"
        return _SOURCE_NAMES.get(sid, "Unidentified")

    speakers = {
        sid: {
            "name": human_labels.get(sid, detect_names.get(sid, default_name(sid))),
            "human": sid in human_confirmed,
            "color_index": idx,
            "default": sid not in human_labels and sid not in detect_names,
            "provisional": sid in provisional_ids and sid not in human_labels,
        }
        for idx, sid in enumerate(spk_order)
    }

    return LiveSpeakerState(
        speakers=speakers,
        assignments=final_assignments,
        splits=splits,
        excluded=excluded,
    )


def snapshot(state: LiveSpeakerState, *, max_bytes: int = 65536) -> dict[str, object]:
    """Produce the bounded snapshot payload for bridge events and responses."""
    spk = (
        [{"id": sid, **info} for sid, info in state.speakers.items()]
        if isinstance(state.speakers, Mapping)
        else list(state.speakers)
    )
    payload: dict[str, object] = {
        "speakers": spk,
        "assignments": dict(state.assignments),
        "notices": getattr(state, "notices", 0),
        "splits": {
            str(parent): list(indexes)
            for parent, indexes in getattr(state, "splits", {}).items()
        },
    }
    # Roster facts are small and authoritative, so truncation never trims them.
    if getattr(state, "roster", ()):
        payload["roster"] = [dict(member) for member in state.roster]
        payload["roster_prior"] = dict(state.roster_prior)
    if getattr(state, "excluded", ()):
        payload["excluded"] = list(state.excluded)

    def _size(data: dict[str, object]) -> int:
        return len(json.dumps(data, separators=(",", ":")).encode("utf-8"))

    if _size(payload) <= max_bytes:
        return payload

    payload["truncated"] = True
    # Unknown omitted IDs remain explicit Unidentified on clients. Preserve
    # durable names/IDs as supplied rather than renumbering the remaining tail.
    payload["assignments"] = {}
    while _size(payload) > max_bytes and payload["speakers"]:
        payload["speakers"] = payload["speakers"][1:]
    items = list(state.assignments.items())
    low, high, best = 0, len(items), 0
    while low <= high:
        mid = (low + high) // 2
        payload["assignments"] = dict(items[-mid:] if mid else [])
        if _size(payload) <= max_bytes:
            best, low = mid, mid + 1
        else:
            high = mid - 1

    payload["assignments"] = dict(items[-best:] if best else [])
    return payload
