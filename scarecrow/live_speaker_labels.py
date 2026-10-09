"""Live speaker label journal, pure fold, and snapshot generation.

This module owns the durable journal of speaker editing operations, the pure
reconciliation fold, and bounded snapshot payload serialization for live
recording sessions.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .live_speaker_split import sub_entry_ids, validate_at_words

JOURNAL_FILENAME = "speaker_ops.jsonl"
MAX_NAME_LENGTH, MAX_ID_LENGTH = 80, 128
_OP_KEYS = {
    "detect": {"op", "op_id", "ts", "entry_id", "speaker_id", "name", "confidence"},
    "label": {"op", "op_id", "ts", "speaker_id", "name"},
    "assign": {"op", "op_id", "ts", "entry_id", "speaker_id", "scope"},
    "merge": {"op", "op_id", "ts", "from_speaker_id", "into_speaker_id"},
    "split": {"op", "op_id", "ts", "entry_id", "at_words"},
    "unsplit": {"op", "op_id", "ts", "entry_id"},
    "undo": {"op", "op_id", "ts", "target_op_id"},
    "snapshot": {"op", "op_id", "ts"},
}


@dataclass(frozen=True, slots=True)
class LiveSpeakerState:
    """Pure folded state of live speaker labels and assignments."""

    speakers: dict[str, dict[str, object]]
    assignments: dict[str, str]
    notices: int = 0
    splits: dict[str, tuple[int, ...]] = field(default_factory=dict)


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
    return res


def append_op(session_dir: Path | str, op: Mapping[str, object]) -> dict[str, object]:
    """Append one validated op to the session journal with assigned op_id and ts."""
    path = Path(session_dir) / JOURNAL_FILENAME
    assigned = {**op, "op_id": uuid.uuid4().hex, "ts": time.time()}
    validated = validate_op(assigned)
    line = json.dumps(validated, separators=(",", ":"), ensure_ascii=False) + "\n"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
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
        for k in ("speaker_id", "from_speaker_id", "into_speaker_id"):
            val = op.get(k)
            if isinstance(val, str) and (m := pattern.match(val)):
                max_n = max(max_n, int(m.group(1)))
    return f"ls:{max_n + 1}"


def speaker_entries(entries: Sequence[object]) -> list[tuple[str, str]]:
    """``(entry_id, source)`` for spoken entries only.

    Notes and other annotations have no speaker; folding them would spend a
    default "Speaker N" number on a speaker the transcript never shows.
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

    undone: set[str] = set()
    for op in reversed(ops):
        if op.get("op") == "undo" and op.get("op_id") not in undone:
            t = op.get("target_op_id")
            if isinstance(t, str) and t:
                undone.add(t)

    active_ops = [
        op for op in ops if op.get("op_id") not in undone and op.get("op") != "undo"
    ]

    # A human unsplit or following-scoped assign blocks the parent's split
    # anywhere in the journal, earlier or later; pre-scan so order cannot win.
    unsplit_parents = {
        str(op.get("entry_id", "")) for op in active_ops if op.get("op") == "unsplit"
    }
    following_parents = {
        str(op.get("entry_id", ""))
        for op in active_ops
        if op.get("op") == "assign" and op.get("scope") == "following"
    }

    redirects: dict[str, str] = {}
    for op in active_ops:
        if op.get("op") == "merge":
            f_id = str(op.get("from_speaker_id", ""))
            i_id = str(op.get("into_speaker_id", ""))
            if f_id and i_id and f_id != i_id:
                curr, vis = i_id, {f_id}
                while curr in redirects and curr not in vis:
                    vis.add(curr)
                    curr = redirects[curr]
                if curr not in vis:
                    redirects[f_id] = i_id

    def canon(sid: str) -> str:
        curr, vis = sid, set()
        while curr in redirects and curr not in vis:
            vis.add(curr)
            curr = redirects[curr]
        return curr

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

    def apply_split(op: Mapping[str, object]) -> None:
        """Expand the parent in place when every split precondition holds."""
        eid = str(op.get("entry_id", ""))
        if eid not in entry_src or eid in splits:
            return
        if eid in unsplit_parents or eid in following_parents:
            return
        if eid in human_assigned:
            return
        cur_spk = assignments.get(eid)
        if cur_spk is None or cur_spk in confirmed_so_far:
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
            for tid in target_ids(eid):
                if tid in assignments and tid not in human_assigned:
                    cur_spk = assignments[tid]
                    if (
                        cur_spk not in confirmed_so_far
                        and t_spk not in confirmed_so_far
                    ):
                        assignments[tid] = t_spk
                        detected_entries.add(tid)
                        update_sticky(tid, t_spk, entry_src.get(tid, "mic"))
        elif ot == "assign":
            eid = str(op.get("entry_id", ""))
            t_spk = canon(str(op.get("speaker_id", "")))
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
    spk_order: list[str] = []
    candidates = [final_assignments[eid] for eid, _ in entry_list] + [
        canon(str(op[k]))
        for op in active_ops
        for k in ("speaker_id", "into_speaker_id")
        if k in op
    ]
    for sid in candidates:
        if sid not in spk_order:
            spk_order.append(sid)

    speakers = {
        sid: {
            "name": human_labels.get(sid, detect_names.get(sid, f"Speaker {idx + 1}")),
            "human": sid in human_confirmed,
            "color_index": idx,
        }
        for idx, sid in enumerate(spk_order)
    }

    return LiveSpeakerState(
        speakers=speakers,
        assignments=final_assignments,
        splits=splits,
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

    def _size(data: dict[str, object]) -> int:
        return len(json.dumps(data, separators=(",", ":")).encode("utf-8"))

    if _size(payload) <= max_bytes:
        return payload

    payload["truncated"] = True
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
