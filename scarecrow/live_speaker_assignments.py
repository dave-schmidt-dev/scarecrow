"""Folded live assignments that know which lines changed since an earlier fold.

A resumed live fold (``live_speaker_fold.FoldRun``) logs every line whose
speaker it changes. Each folded state's ``assignments`` is a
:class:`TrackedAssignments` stamped with that log and its length, so the bridge
writer can turn the previous frame's assignments into this frame's from the
logged lines alone instead of parsing and diffing the whole snapshot.

The run's log and line order are append-only lists shared with these maps;
a reader on another thread only ever slices the part a map's stamp covers.
"""

from __future__ import annotations

from collections.abc import Iterable

# A run's change log is replaced by a fresh one past this many lines, so the
# next frame after that goes full instead of the log growing without bound.
MAX_LOG = 1 << 16


class TrackedAssignments(dict):
    """``line -> speaker`` of one fold, read-only, with its change stamp.

    The map holds the lines ``order[start:start + len(self)]`` of its run (all
    of them unless a snapshot kept only the latest). Copy it (``dict(m)``) to
    edit.
    """

    __slots__ = ("_log", "_order", "_start", "_version")

    def __init__(
        self,
        items: Iterable,
        *,
        log: list,
        version: int,
        order: list,
        start: int = 0,
    ) -> None:
        dict.__init__(self, items)
        self._log, self._version, self._order, self._start = log, version, order, start

    def _refuse(self, *_args, **_kwargs):
        raise TypeError("folded assignments are shared and read-only; copy first")

    __setitem__ = __delitem__ = __ior__ = _refuse
    clear = pop = popitem = setdefault = update = _refuse

    def copy(self) -> dict[str, str]:
        return dict(self)

    def __copy__(self) -> dict[str, str]:
        return dict(self)

    def __deepcopy__(self, memo) -> dict[str, str]:
        return dict(self)

    def __reduce__(self):
        return (dict, (dict(self),))

    def latest(self, count: int) -> TrackedAssignments:
        """The same stamp over only the last ``count`` lines."""
        start = len(self) - count
        items = list(self.items())[start:] if count else []
        return TrackedAssignments(
            items,
            log=self._log,
            version=self._version,
            order=self._order,
            start=self._start + start,
        )

    def patch_from(self, base: object) -> dict[str, object] | None:
        """``{"set", "unset"}`` turning ``base`` into this map, or None.

        None means ``base`` is not an earlier map of the same run, so only a
        full comparison can relate them. ``unset`` is sorted, as a diff of the
        sorted wire JSON lists it.
        """
        if (
            not isinstance(base, TrackedAssignments)
            or base._log is not self._log
            or base._version > self._version
        ):
            return None
        order = self._order
        old_start, old_end, start = base._start, base._start + len(base), self._start
        changed = set(self._log[base._version : self._version])
        if start < old_start:  # the window grew back over older lines
            changed.update(order[start:old_start])
        unset = sorted(order[old_start : min(start, old_end)])
        changes = {}
        for key in changed:
            value = self.get(key)
            if value is not None and base.get(key) != value:
                changes[key] = value
        return {"set": changes, "unset": unset}
