"""The live speaker reconciliation fold, resumable for a live journal.

``fold`` replays every active journal op over the transcript entries. During a
recording almost every write is a ``detect`` on a recent line, appended while
the transcript only grows, yet each write and snapshot used to refold the whole
journal: O(J + n) per update. A :class:`FoldRun` keeps the fold's working state
so ``live_speaker_journal_view`` can apply just the new detections and lines.

Lines not transcribed yet are represented by one :class:`_Tail` per source at
the end of the entry list. A tail is never named by an op, so it never stops a
carry and never changes a real line's result, yet it goes through every op
exactly as a later line of its source would: carries, ``following`` assigns and
merges all reach it. A line appended later therefore starts with its tail's
speaker, which is what a full fold that had the line from the start gives it.
"""

from __future__ import annotations

import heapq
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from .live_speaker_assignments import MAX_LOG, TrackedAssignments
from .live_speaker_carry import StickyCarry
from .live_speaker_roster import (
    active_members,
    excluded_entries,
    fold_roster,
    human_bind_seed_entries,
)
from .live_speaker_roster_run import RosterRun
from .live_speaker_split import sub_entry_ids

# The Mac fallback's source spellings (ScarecrowSpeakerTurn.defaultName).
_SOURCE_NAMES = {
    **dict.fromkeys(("ls:mic", "ls:microphone", "ls:"), "Mic speaker"),
    **dict.fromkeys(("ls:sys", "ls:system"), "System speaker"),
}
_DEFAULT_SOURCES = ("mic", "sys")


@dataclass(frozen=True, slots=True)
class LiveSpeakerState:
    """Pure folded state of live speaker labels and assignments."""

    speakers: dict[str, dict[str, object]]
    assignments: dict[str, str]
    notices: int = 0
    splits: dict[str, tuple[int, ...]] = field(default_factory=dict)
    # Closed-set roster (empty tuple = open-set): members in roster order with
    # ``color_index``, the per-source fallback member ids, and entries with
    # explicit human assignments when a configured source identity is active.
    roster: tuple[dict[str, object], ...] = ()
    roster_prior: dict[str, str] = field(default_factory=dict)
    human_entries: frozenset[str] = frozenset()
    excluded: tuple[str, ...] = ()


def default_speaker_id(source: str) -> str:
    """Sticky default speaker id of ``source`` (``ls:mic``, ``ls:sys``)."""
    return f"ls:{source}"


def entry_pairs(entries: Sequence[object]) -> list[tuple[str, str]]:
    """``(entry_id, source)`` of each fold input: pairs, entries or mappings."""
    pairs: list[tuple[str, str]] = []
    for it in entries:
        if isinstance(it, (tuple, list)) and len(it) >= 2:
            pairs.append((str(it[0]), str(it[1])))
        elif hasattr(it, "entry_id"):
            pairs.append((str(it.entry_id), str(getattr(it, "source", "mic"))))
        elif isinstance(it, Mapping):
            pairs.append((str(it.get("entry_id", "")), str(it.get("source", "mic"))))
    return pairs


class _Tail:
    """The next, not yet transcribed line of one source (see the module doc)."""

    __slots__ = ("source",)

    def __init__(self, source: str) -> None:
        self.source = source

    def __repr__(self) -> str:
        return f"_Tail({self.source!r})"


def _default_name(sid: str) -> str:
    numeric = re.fullmatch(r"ls:(\d+)", sid)
    # A numbered voice shows its own number, stable through roster removal and
    # merging; source defaults are named for their source, never numbered.
    if numeric:
        return f"Speaker {int(numeric[1])}"
    return _SOURCE_NAMES.get(sid, "Unidentified")


class FoldRun:
    """One fold's working state: ``apply`` each active op, then ``finish``.

    With ``resumable`` the run keeps a tail per source and tracks which lines
    change, so ``append_entries`` and further ``detect`` ops followed by
    ``finish`` cost the change, not the transcript. Under a roster the open-set
    half resumes the same way and a :class:`RosterRun` keeps the roster half.
    """

    def __init__(
        self,
        active_ops: Sequence[Mapping[str, object]],
        entry_list: list[tuple[str, str]],
        canon,
        *,
        resumable: bool = False,
        source_default_names: Mapping[str, str] | None = None,
    ) -> None:
        self.active_ops = active_ops
        self.canon = canon
        self.source_default_names = dict(source_default_names or {})
        self.members = active_members(active_ops)
        # Lookahead sets: a later unsplit or ``following`` assign protects a line
        # from an earlier split, so they are read from every active op up front.
        self._unsplit_parents = {
            str(op.get("entry_id", ""))
            for op in active_ops
            if op.get("op") == "unsplit"
        }
        self._following_parents = {
            str(op.get("entry_id", ""))
            for op in active_ops
            if op.get("op") == "assign" and op.get("scope") == "following"
        }
        self.human_confirmed: set[str] = set()
        self.human_labels: dict[str, str] = {}
        self.detect_names: dict[str, str] = {}

        self.entry_list = entry_list
        self.resumable = resumable
        self.tails: dict[str, _Tail] = {}
        if self.resumable:
            for source in (*_DEFAULT_SOURCES, *(src for _, src in entry_list)):
                if source not in self.tails:
                    self.tails[source] = _Tail(source)
            entry_list.extend((tail, src) for src, tail in self.tails.items())
        # One sticky default per source. Its id names the source, so it is stable
        # across folds and never collides with allocated numeric ``ls:<n>`` ids;
        # a human op that names it (rename, merge) keeps addressing the same turns.
        self.assignments: dict = {}
        self.human_assigned: set = set()
        self.detected_entries: set = set()
        for eid, src in entry_list:
            self.assignments[eid] = canon(default_speaker_id(src))
        self.entry_src = dict(entry_list)
        self._human_bind_seeds = (
            human_bind_seed_entries(active_ops, self.members, self.entry_src)
            if self.members
            else frozenset()
        )
        self.splits: dict[str, tuple[int, ...]] = {}
        # First position of each entry, where its carry-over starts. Rebuilt when
        # a split reshapes the list.
        self.first_index: dict = {}
        self._index_entries()
        self.carry = StickyCarry(
            entry_list,
            self.first_index,
            self.assignments,
            self.human_assigned,
            self.detected_entries,
        )
        # Confirmation applies from the human op onward: an earlier detection
        # into a speaker the user later names keeps its turns.
        self.confirmed_so_far: set[str] = set()
        self.following_protected: set = set()
        self.provisional_ids: set[str] = set()
        self.human_targets: set[str] = set()
        # Resume bookkeeping, filled by the first ``finish`` of a resumable run.
        self.referenced: set[str] = set()
        self._final: dict[str, str] | None = None
        self._dirty: set = set()
        self._heaps: dict[str, list[int]] = {}
        self._op_speakers: dict[str, None] = {}
        self._excluded: tuple[str, ...] = ()
        self._roster: RosterRun | None = None
        # Lines in ``_final`` order, and each line whose speaker a resume
        # changed (see live_speaker_assignments). Both only grow.
        self._order: list[str] = []
        self._log: list[str] = []

    # -- ops ---------------------------------------------------------------

    def _index_entries(self) -> None:
        self.first_index.clear()
        for i, (ek, _) in enumerate(self.entry_list):
            self.first_index.setdefault(ek, i)

    def _target_ids(self, eid: str) -> list[str]:
        """Ops naming an effectively split parent apply to every sub-entry."""
        at_words = self.splits.get(eid)
        return [eid] if at_words is None else sub_entry_ids(eid, at_words)

    def _note_names(self, op: Mapping[str, object]) -> None:
        canon, ot = self.canon, op.get("op")
        if ot == "label":
            sid = canon(str(op["speaker_id"]))
            self.human_confirmed.add(sid)
            self.human_labels[sid] = str(op["name"])
        elif ot == "merge":
            i_id = canon(str(op["into_speaker_id"]))
            f_id = canon(str(op["from_speaker_id"]))
            self.human_confirmed.add(i_id)
            if f_id in self.human_labels and i_id not in self.human_labels:
                self.human_labels[i_id] = self.human_labels[f_id]
        elif ot == "detect":
            sid, name = canon(str(op["speaker_id"])), op.get("name")
            if isinstance(name, str) and name:
                self.detect_names[sid] = name

    def apply(self, op: Mapping[str, object]) -> None:
        """Replay one active op, in journal order."""
        self._note_names(op)
        ot = op.get("op")
        if ot == "label":
            self.confirmed_so_far.add(self.canon(str(op["speaker_id"])))
        elif ot == "detect":
            self._detect(op)
        elif ot == "assign":
            self._assign(op)
        elif ot == "merge":
            self.carry.flush()
            f_spk = self.canon(str(op.get("from_speaker_id", "")))
            i_spk = self.canon(str(op.get("into_speaker_id", "")))
            self.confirmed_so_far.add(i_spk)
            for k, v in list(self.assignments.items()):
                if v == f_spk:
                    self.assignments[k] = i_spk
        elif ot == "split":
            eid = str(op.get("entry_id", ""))
            if eid in self.first_index:
                self.carry.before_split(eid, self.entry_src[eid])
            self._apply_split(op)

    def _detect(self, op: Mapping[str, object]) -> None:
        eid = str(op.get("entry_id", ""))
        t_spk = self.canon(str(op.get("speaker_id", "")))
        promotion = op.get("promotion") is True
        if op.get("provisional") is True:
            # A speaker the user already chose is not a candidate, even when a
            # stabilizing voice adopts it.
            if t_spk not in self.human_targets:
                self.provisional_ids.add(t_spk)
        elif promotion:
            self.provisional_ids.discard(t_spk)
        assignments, detected = self.assignments, self.detected_entries
        for tid in self._target_ids(eid):
            if tid not in assignments or tid in self.human_assigned:
                continue
            if promotion and tid in self.following_protected:
                continue
            src = self.entry_src.get(tid, "mic")
            has_name = t_spk in self.human_labels or t_spk in self.detect_names
            if (
                src in self.source_default_names
                and assignments[tid] == self.canon(default_speaker_id(src))
                and (t_spk in self.provisional_ids or not has_name)
            ):
                # The configured identity is a display fallback until a named,
                # confirmed detection or a human correction supplies evidence.
                continue
            # A source default or sticky carry-over is only a placeholder, so any
            # detection replaces it, even into a named speaker. A detected turn is
            # evidence: naming its speaker keeps it there.
            if tid not in detected or (
                assignments[tid] not in self.confirmed_so_far
                and (promotion or t_spk not in self.confirmed_so_far)
            ):
                self.carry.before_write(tid, src, carries=not promotion)
                assignments[tid] = t_spk
                self._dirty.add(tid)
                detected.add(tid)
                if not promotion:
                    self.carry.start(tid, t_spk, src)

    def _assign(self, op: Mapping[str, object]) -> None:
        self.carry.flush()
        eid = str(op.get("entry_id", ""))
        t_spk = self.canon(str(op.get("speaker_id", "")))
        self.human_targets.add(t_spk)
        assignments = self.assignments
        for tid in self._target_ids(eid):
            if tid not in assignments:
                continue
            old_spk = assignments[tid]
            assignments[tid] = t_spk
            self.human_assigned.add(tid)
            self.detected_entries.discard(tid)
            if op.get("scope") == "following":
                # Later turns follow the correction without being pinned, so a
                # confident later detection can still change them.
                found = False
                for ek, _ in self.entry_list:
                    if ek == tid:
                        found = True
                    elif (
                        found
                        and ek not in self.human_assigned
                        and assignments.get(ek) == old_spk
                    ):
                        assignments[ek] = t_spk
                        self.detected_entries.discard(ek)
                        self.following_protected.add(ek)

    def _apply_split(self, op: Mapping[str, object]) -> None:
        """Expand the parent in place when every split precondition holds."""
        eid = str(op.get("entry_id", ""))
        if eid not in self.entry_src or eid in self.splits:
            return
        if eid in self._unsplit_parents or eid in self._following_parents:
            return
        if eid in self.human_assigned or eid in self._human_bind_seeds:
            return
        cur_spk = self.assignments.get(eid)
        # As for detections, only a detected line on a named speaker is
        # evidence; a placeholder on a named default can still split.
        if cur_spk is None or (
            cur_spk in self.confirmed_so_far and eid in self.detected_entries
        ):
            return
        raw_words = op.get("at_words")
        if not isinstance(raw_words, (list, tuple)) or not raw_words:
            return
        at_words = tuple(int(w) for w in raw_words)
        sub_ids = sub_entry_ids(eid, at_words)
        src = self.entry_src[eid]
        index = self.first_index[eid]
        self.entry_list[index : index + 1] = [(sid, src) for sid in sub_ids]
        self._index_entries()
        self.carry.after_split(index, len(sub_ids) - 1)
        was_detected = eid in self.detected_entries
        self.detected_entries.discard(eid)
        self.assignments.pop(eid, None)
        for sid in sub_ids:
            self.entry_src[sid] = src
            self.assignments[sid] = cur_spk
            if was_detected:
                self.detected_entries.add(sid)
        self.splits[eid] = at_words

    # -- results -----------------------------------------------------------

    def _real_entries(self):
        return (pair for pair in self.entry_list if not isinstance(pair[0], _Tail))

    def _eligible(self, sid: str) -> bool:
        # Overflow/unattributed evidence is assignment-only. These IDs are
        # unique per entry and must not become renameable roster identities.
        return not sid.startswith("ls:unknown:") or sid in self.human_labels

    def _speakers(self, spk_order: Sequence[str]) -> dict[str, dict[str, object]]:
        labels, names = self.human_labels, self.detect_names
        configured_ids = {
            self.canon(default_speaker_id(source)): name
            for source, name in self.source_default_names.items()
        }
        ordered_ids = list(dict.fromkeys([*spk_order, *configured_ids]))
        return {
            sid: {
                "name": labels.get(
                    sid, names.get(sid, configured_ids.get(sid, _default_name(sid)))
                ),
                "human": sid in self.human_confirmed,
                "color_index": idx,
                "default": sid not in labels and sid not in names,
                **({"configured": True} if sid in configured_ids else {}),
                "provisional": sid in self.provisional_ids and sid not in labels,
            }
            for idx, sid in enumerate(ordered_ids)
        }

    def finish(self) -> LiveSpeakerState:
        """The folded state; a resumable run stays usable afterwards."""
        self.carry.flush()
        if self._final is not None:
            return self._finish_resumed()
        canon = self.canon
        # Entry order, with split parts where their parent was.
        final = {eid: canon(self.assignments[eid]) for eid, _ in self._real_entries()}
        excluded = excluded_entries(self.active_ops, self.splits)
        if self.members and self.resumable:
            self._roster = RosterRun(
                self.members,
                self.active_ops,
                canon,
                self.source_default_names,
            )
            self._keep(final, {}, excluded)
            return self._roster_state()
        if self.members:
            resolved = fold_roster(
                self.members,
                self.active_ops,
                list(self._real_entries()),
                final,
                {**self.detect_names, **self.human_labels},
                canon,
                excluded,
                source_default_names=self.source_default_names,
            )
            return LiveSpeakerState(
                speakers=resolved.speakers,
                assignments=resolved.assignments,
                splits=self.splits,
                roster=resolved.roster,
                roster_prior=resolved.prior,
                human_entries=resolved.human_entries,
                excluded=excluded,
            )
        spk_order: dict[str, None] = {}
        for sid in final.values():
            if sid not in spk_order and self._eligible(sid):
                spk_order[sid] = None
        op_speakers: dict[str, None] = {}
        for op in self.active_ops:
            self._note_op_speakers(op, op_speakers)
        for sid in op_speakers:
            spk_order.setdefault(sid, None)
        if not self.resumable:
            return LiveSpeakerState(
                speakers=self._speakers(list(spk_order)),
                assignments=final,
                splits=self.splits,
                human_entries=(
                    frozenset(self.human_assigned)
                    if self.source_default_names
                    else frozenset()
                ),
                excluded=excluded,
            )
        self._keep(final, op_speakers, excluded)
        for index, (eid, _) in enumerate(self.entry_list):
            if not isinstance(eid, _Tail):
                sid = final[eid]
                if self._eligible(sid):
                    self._heaps.setdefault(sid, []).append(index)
        return self._state(list(spk_order))

    def _keep(self, final: dict, op_speakers: dict, excluded: tuple) -> None:
        """Start resume bookkeeping from the first ``finish``'s results."""
        self._final, self._op_speakers, self._excluded = final, op_speakers, excluded
        self._order = list(final)
        self._dirty.clear()
        self.carry.painted = self._dirty
        for op in self.active_ops:
            self.referenced.add(str(op.get("entry_id", "")))

    def _roster_state(self) -> LiveSpeakerState:
        resolved = self._roster.resolve(
            list(self._real_entries()),
            self._final,
            {**self.detect_names, **self.human_labels},
            self._excluded,
        )
        return LiveSpeakerState(
            speakers=resolved.speakers,
            assignments=resolved.assignments,
            splits=dict(self.splits),
            roster=resolved.roster,
            roster_prior=resolved.prior,
            human_entries=resolved.human_entries,
            excluded=self._excluded,
        )

    def _note_op_speakers(self, op: Mapping[str, object], into: dict) -> None:
        for key in ("speaker_id", "into_speaker_id"):
            if key in op:
                sid = self.canon(str(op[key]))
                if self._eligible(sid):
                    into.setdefault(sid, None)

    def _state(self, spk_order: Sequence[str]) -> LiveSpeakerState:
        # Copies: the run keeps changing; a returned state must not.
        return LiveSpeakerState(
            speakers=self._speakers(spk_order),
            assignments=TrackedAssignments(
                self._final,
                log=self._log,
                version=len(self._log),
                order=self._order,
            ),
            splits=dict(self.splits),
            human_entries=(
                frozenset(self.human_assigned)
                if self.source_default_names
                else frozenset()
            ),
            excluded=self._excluded,
        )

    # -- resume (resumable runs after their first finish) ------------------

    def can_append(self, pairs: Sequence[tuple[str, str]]) -> bool:
        """Whether ``pairs`` can join as new lines without a full refold."""
        seen = set()
        for eid, src in pairs:
            if (
                src not in self.tails
                or eid in self.first_index
                or eid in self.referenced
                or eid in seen
            ):
                return False
            seen.add(eid)
        return True

    def can_apply(self, ops: Sequence[Mapping[str, object]]) -> bool:
        """Whether appended ``detect`` ops can be replayed without a full refold."""
        return self._roster is None or self._roster.can_apply(ops)

    def append_entries(self, pairs: Sequence[tuple[str, str]]) -> None:
        """Add new lines (``can_append`` checked); each starts as its tail."""
        tails = len(self.tails)
        for eid, src in pairs:
            tail = self.tails[src]
            at = len(self.entry_list) - tails
            self.entry_list.insert(at, (eid, src))
            self.first_index[eid] = at
            for offset, (tail_id, _) in enumerate(self.entry_list[at + 1 :], at + 1):
                self.first_index[tail_id] = offset
            self.entry_src[eid] = src
            self.assignments[eid] = self.assignments[tail]
            if self._final is not None:  # reserve its place, in line order
                self._final[eid] = None
                self._order.append(eid)
            if tail in self.following_protected:
                self.following_protected.add(eid)
            self._dirty.add(eid)

    def apply_detect(self, op: Mapping[str, object]) -> None:
        """Replay one appended ``detect`` op (the caller checked the kind)."""
        self.referenced.add(str(op.get("entry_id", "")))
        self._note_op_speakers(op, self._op_speakers)
        self.apply(op)
        if self._roster is not None:
            self._roster.apply_detect(op)

    def _finish_resumed(self) -> LiveSpeakerState:
        final, canon, heaps = self._final, self.canon, self._heaps
        if self._roster is not None:
            for eid in self._dirty:
                if not isinstance(eid, _Tail):
                    final[eid] = canon(self.assignments[eid])
            self._dirty.clear()
            return self._roster_state()
        for eid in self._dirty:
            if isinstance(eid, _Tail):
                continue
            sid = canon(self.assignments[eid])
            if final.get(eid) != sid:
                final[eid] = sid
                self._log.append(eid)
                if self._eligible(sid):
                    heapq.heappush(heaps.setdefault(sid, []), self.first_index[eid])
        self._dirty.clear()
        if len(self._log) > MAX_LOG:  # a fresh log: the next frame goes full
            self._log = []
        firsts = []
        for sid, heap in list(heaps.items()):
            # Lazy deletion: a line that left this speaker is dropped on reading.
            while heap and final[self.entry_list[heap[0]][0]] != sid:
                heapq.heappop(heap)
            if heap:
                firsts.append((heap[0], sid))
            else:
                del heaps[sid]
        spk_order = {sid: None for _, sid in sorted(firsts)}
        for sid in self._op_speakers:
            spk_order.setdefault(sid, None)
        return self._state(list(spk_order))


def fold(
    ops: Sequence[Mapping[str, object]],
    entries: Sequence[object],
    *,
    source_default_names: Mapping[str, str] | None = None,
) -> LiveSpeakerState:
    """Pure reconciliation fold of journal ops over transcript entries."""
    from .live_speaker_changes import canonicalizer, reconciled_ops

    active_ops = reconciled_ops(ops)
    return fold_active(
        active_ops,
        canonicalizer(active_ops),
        entries,
        source_default_names=source_default_names,
    )


def fold_active(
    active_ops, canon, entries, *, resumable=False, source_default_names=None
):
    """``fold`` of already reconciled ops; returns the run when ``resumable``."""
    run = FoldRun(
        active_ops,
        entry_pairs(entries),
        canon,
        resumable=resumable,
        source_default_names=source_default_names,
    )
    for op in active_ops:
        run.apply(op)
    state = run.finish()
    return (state, run) if resumable else state
