"""Frozen eager ``fold`` from 2794bf0d: the equivalence reference for the lazy carry.

Copied verbatim except for imports. Do not edit to follow ``live_speaker_labels``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from scarecrow.live_speaker_labels import (
    _SOURCE_NAMES,
    LiveSpeakerState,
    default_speaker_id,
)
from scarecrow.live_speaker_roster import (
    active_members,
    excluded_entries,
    fold_roster,
    human_bind_seed_entries,
)
from scarecrow.live_speaker_split import sub_entry_ids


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

    from scarecrow.live_speaker_changes import canonicalizer, reconciled_ops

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
