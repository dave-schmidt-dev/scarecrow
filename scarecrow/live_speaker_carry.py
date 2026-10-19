"""Lazy sticky carry-forward for the live speaker fold.

A detection carries its speaker onto the following lines of the same source
until the first human-assigned or detected line. Painted eagerly, a journal
replayed in transcript order walked from every detection to the end of the
transcript: O(n) per detection and O(n^2) per fold. Each source here keeps one
unpainted tail (``cursor``, speaker), painted only as far as a later op needs,
so in-order detections cost the gap between them and a fold stays linear.

The result is exactly the eager paint. That holds because nothing inside an
unpainted tail changes before it is painted: a detection paints up to its
line first, a promotion, assignment, merge or the end paints everything, and
a split paints through its line and then shifts the cursors.
"""

from __future__ import annotations


class StickyCarry:
    """Pending carry-forward per source over a fold's mutable entry state.

    ``entry_list``, ``first_index``, ``assignments``, ``human_assigned`` and
    ``detected_entries`` are the fold's own objects, read live.
    """

    def __init__(
        self, entry_list, first_index, assignments, human_assigned, detected_entries
    ):
        self._entries = entry_list
        self._first = first_index
        self._assignments = assignments
        self._human = human_assigned
        self._detected = detected_entries
        # source -> [cursor, speaker, start entry id]; positions before the cursor
        # are already painted.
        self._pending: dict[str, list] = {}
        self.visits = 0
        # When set, every line a carry paints is added (a resumed fold's changes).
        self.painted: set | None = None

    def _walk(self, start, stop, speaker, source, skip) -> bool:
        """Eager paint of ``[start, stop)``; False when a barrier ends it first."""
        entries, assignments = self._entries, self._assignments
        for index in range(start, stop):
            self.visits += 1
            entry_id, entry_source = entries[index]
            if entry_id != skip and entry_source == source:
                if entry_id in self._human or entry_id in self._detected:
                    return False
                assignments[entry_id] = speaker
                if self.painted is not None:
                    self.painted.add(entry_id)
        return True

    def _paint(self, source: str, stop: int) -> None:
        """Paint ``source``'s tail up to ``stop``; a barrier completes it."""
        pending = self._pending.get(source)
        if pending is None or stop <= pending[0]:
            return
        cursor, speaker, skip = pending
        if self._walk(cursor, stop, speaker, source, skip):
            pending[0] = stop
        else:
            del self._pending[source]

    def flush(self, source: str | None = None) -> None:
        """Paint every pending tail (or ``source``'s) to the end."""
        for key in [source] if source is not None else list(self._pending):
            self._paint(key, len(self._entries))
            self._pending.pop(key, None)

    def before_write(self, entry_id: str, source: str, *, carries: bool) -> None:
        """Make the tail exact up to a detection about to write ``entry_id``.

        A carrying detection is followed by ``start``, which supersedes the tail
        after its line. A promotion writes without carrying, so the tail beyond
        it must be painted now, before its line becomes a barrier.
        """
        pending = self._pending.get(source)
        if pending is None or self._first[entry_id] < pending[0]:
            return
        if carries:
            self._paint(source, self._first[entry_id])
        else:
            self.flush(source)

    def start(self, entry_id: str, speaker: str, source: str) -> None:
        """Begin carrying ``speaker`` from ``entry_id`` (after ``before_write``)."""
        index = self._first[entry_id]
        pending = self._pending.get(source)
        if pending is not None and index < pending[0]:
            # Behind an existing tail: paint the gap now; reaching the tail means
            # this carry would overwrite all of it, so it takes the tail over.
            if self._walk(index + 1, pending[0], speaker, source, entry_id):
                self._pending[source] = [pending[0], speaker, entry_id]
        else:
            self._pending[source] = [index + 1, speaker, entry_id]
        if len(self._first) != len(self._entries):
            # Duplicate ids make carries interact through their skipped start
            # line; paint eagerly, exactly as the reference does.
            self.flush(source)

    def before_split(self, entry_id: str, source: str) -> None:
        """Paint ``source`` through the line a split reads and replaces."""
        self._paint(source, self._first[entry_id] + 1)

    def after_split(self, index: int, added: int) -> None:
        """Shift tails past a split line that became ``added + 1`` lines."""
        for pending in self._pending.values():
            if pending[0] > index:
                pending[0] += added
