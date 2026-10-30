"""Derived facts of a live speaker journal, extended as the journal grows.

Every detection used to rebuild the same facts from the whole journal several
times over: undo/merge resolution (``active_ops``) about three times, the
canonicalizer, the roster, the next free id and one full fold per admission.
A :class:`JournalView` keeps them per session and extends them in place when
the journal only gained ``detect`` ops, the shape of nearly every live write.

That is exact because a ``detect`` changes nothing already resolved: it is
never an undo or merge, an earlier undo cannot target it, and it only adds to
the ids a later merge may name. So ``active_ops(ops + [detect])`` is
``active_ops(ops) + [detect]`` with the same canonicalizer. Any other op, a
journal that did not only grow, or entries that did not only grow rebuild the
view (or its fold) from scratch, which is the single source of truth.

A view recognizes a journal that only grew by object identity:
``read_journal`` hands out the same :class:`JournalOp` objects for an
unchanged prefix. Ops a writer admitted in memory (a backfill's projection)
are matched by value once they are read back from the file.
"""

from __future__ import annotations

import re
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .live_speaker_changes import active_ops, canonicalizer
from .live_speaker_fold import LiveSpeakerState, entry_pairs, fold_active
from .live_speaker_journal_reads import JournalOp
from .live_speaker_roster import active_members, referenced_ids

_MAX_VIEWS = 4
_NUMERIC_ID = re.compile(r"^ls:(\d+)$")
_LOCK = threading.RLock()
_VIEWS: OrderedDict[str, JournalView] = OrderedDict()


@dataclass(frozen=True)
class JournalFacts:
    """What writers and the detector read from a journal, as of one read.

    ``human`` holds the undo-resolved ops other than ``detect`` (assigns,
    excludes, rosters, ...) and ``raw_human`` the same kinds before undo: the
    detector's human-op scans need only those, not every detection.
    """

    canon: object
    human: tuple[Mapping[str, object], ...]
    raw_human: tuple[Mapping[str, object], ...]
    members: tuple[dict[str, str], ...]
    next_speaker_id: str


class JournalView:
    """One session's derived journal facts and resumable fold."""

    def __init__(
        self, ops: Sequence[Mapping[str, object]], source_default_names=None
    ) -> None:
        self.ops = list(ops)
        self.source_default_names = dict(source_default_names or {})
        self._committed = 0
        while self._committed < len(self.ops) and isinstance(
            self.ops[self._committed], JournalOp
        ):
            self._committed += 1
        self.active = active_ops(self.ops)
        self.canon = canonicalizer(self.active)
        self.raw_human = [op for op in self.ops if op.get("op") != "detect"]
        self.human = [op for op in self.active if op.get("op") != "detect"]
        self.members = active_members(self.active)
        self.max_id = 0
        for op in self.ops:
            self._note_ids(op)
        self._run = None
        self._run_ops = 0
        self._run_input: list | None = None
        self._entry_ids: set[str] = set()
        # Observable work counters (tests and benchmarks).
        self.extended_ops = 0
        self.folds = 0
        self.resumes = 0

    def _note_ids(self, op: Mapping[str, object]) -> None:
        for value in referenced_ids(op):
            if match := _NUMERIC_ID.match(value):
                self.max_id = max(self.max_id, int(match.group(1)))

    def _matched(self, ops: Sequence[Mapping[str, object]]) -> bool:
        """Whether ``ops`` starts with every op this view holds."""
        held = self.ops
        n = len(held)
        if len(ops) < n:
            return False
        if n == 0 or (ops[n - 1] is held[n - 1] and ops[0] is held[0]):
            return True
        # Ops admitted in memory may since have been read back as JournalOps.
        c = self._committed
        if c and not (ops[c - 1] is held[c - 1] and ops[0] is held[0]):
            return False
        if list(ops[c:n]) != held[c:n]:
            return False
        held[c:n] = ops[c:n]
        while self._committed < n and isinstance(held[self._committed], JournalOp):
            self._committed += 1
        return True

    def extend(self, ops: Sequence[Mapping[str, object]]) -> bool:
        """Take ``ops`` if they only add ``detect`` ops; False means rebuild."""
        if not self._matched(ops):
            return False
        new = ops[len(self.ops) :]
        if any(op.get("op") != "detect" for op in new):
            return False
        for op in new:
            if self._committed == len(self.ops) and isinstance(op, JournalOp):
                self._committed += 1
            self.ops.append(op)
            self.active.append(op)
            self._note_ids(op)
        self.extended_ops += len(new)
        return True

    def facts(self) -> JournalFacts:
        return JournalFacts(
            canon=self.canon,
            human=tuple(self.human),
            raw_human=tuple(self.raw_human),
            members=tuple(dict(member) for member in self.members),
            next_speaker_id=f"ls:{self.max_id + 1}",
        )

    def knows_entry(self, entry_id: object) -> bool:
        """Whether the last folded entries listed ``entry_id`` as a line."""
        return entry_id in self._entry_ids

    def state(self, entries: Sequence[object]) -> LiveSpeakerState:
        """``fold(self.ops, entries)``, resumed when only lines and detects grew."""
        resumed = self._resume(entries)
        return resumed if resumed is not None else self._fold(entries)

    def _resume(self, entries: Sequence[object]) -> LiveSpeakerState | None:
        run, held = self._run, self._run_input
        if run is None or held is None or len(entries) < len(held):
            return None
        if list(entries[: len(held)]) != held:
            return None
        pairs = entry_pairs(entries[len(held) :])
        if not run.can_append(pairs) or not run.can_apply(self.active[self._run_ops :]):
            return None
        run.append_entries(pairs)
        for op in self.active[self._run_ops :]:
            run.apply_detect(op)
        self._run_ops = len(self.active)
        self._run_input = list(entries)
        self._entry_ids.update(eid for eid, _ in pairs)
        self.resumes += 1
        return run.finish()

    def _fold(self, entries: Sequence[object]) -> LiveSpeakerState:
        self.folds += 1
        state, run = fold_active(
            list(self.active),
            self.canon,
            entries,
            resumable=True,
            source_default_names=self.source_default_names,
        )
        self._entry_ids = {eid for eid, _ in entry_pairs(entries)}
        self._run, self._run_ops = run, len(self.active)
        self._run_input = list(entries)
        return state


def journal_view(
    session_dir: Path | str, ops: Sequence[Mapping[str, object]]
) -> JournalView:
    """The session's view of ``ops`` (a ``read_ops`` list, maybe projected).

    Call under ``locked()`` and finish with the view before releasing it.
    """
    key = str(Path(session_dir).absolute())
    view = _VIEWS.pop(key, None)
    if view is None or not view.extend(ops):
        from .mic_speaker_defaults import read_session_mic_speaker_default_identity

        default_identity = read_session_mic_speaker_default_identity(Path(session_dir))
        defaults = {"mic": default_identity} if default_identity else None
        view = JournalView(ops, defaults)
    _VIEWS[key] = view
    while len(_VIEWS) > _MAX_VIEWS:
        _VIEWS.popitem(last=False)
    return view


def locked():
    """The lock every view use holds (views are shared across threads)."""
    return _LOCK


def journal_facts(
    session_dir: Path | str, ops: Sequence[Mapping[str, object]]
) -> JournalFacts:
    """Canonicalizer, human ops, roster and next id of ``ops``."""
    with _LOCK:
        return journal_view(session_dir, ops).facts()


def read_facts(session_dir: Path | str) -> JournalFacts:
    """``journal_facts`` of the session's journal as read now."""
    from .live_speaker_labels import read_ops

    return journal_facts(session_dir, read_ops(session_dir)[0])


def session_fold(
    session_dir: Path | str,
    ops: Sequence[Mapping[str, object]],
    entries: Sequence[object],
) -> LiveSpeakerState:
    """``fold(ops, entries)`` for a live session, resumed where it can be."""
    with _LOCK:
        return journal_view(session_dir, ops).state(entries)


def reset() -> None:
    """Forget every view (tests)."""
    with _LOCK:
        _VIEWS.clear()
