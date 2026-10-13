"""Roster, voice-binding and line-removal effects on the running live summary.

A ``roster``, ``bind`` or ``exclude`` journal op can change who said a line the
summary already covers, or hide a line it has not covered yet. The scheduler
polls the journal and calls these helpers with its lock held:

* a ``roster``/``bind`` (or the undo of one) that moves an already summarized
  line baselines the context-rebase evidence, so the existing rebase re-derives
  the stored attribution; it raises ``attribution_may_lag`` instead when the
  child cannot run or has rejected context rebases;
* a removed line leaves the pending batch (and returns on undo) and raises the
  same warning when it was already summarized, since history cannot unsay it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from scarecrow.live_speaker_roster import ROSTER_OPS

ATTRIBUTION_MAY_LAG = "attribution_may_lag"
_MOVING_OPS = frozenset({"roster", "bind"})


class LiveSummaryRosterMixin:
    """Journal-driven history and pending-line upkeep for the live scheduler."""

    def _note_roster_history(
        self, new_ops: Sequence[Mapping], ops: Sequence[Mapping]
    ) -> None:
        """Re-derive or flag summarized lines a roster-family op moved or hid.

        Runs before ``self._speaker_ops`` takes ``ops``, so that attribute is
        still the journal the stored summary was written against.
        """
        if self._stored_state is None or not self._included_entries:
            return
        undone = {op.get("target_op_id") for op in new_ops if op.get("op") == "undo"}
        kinds = {op.get("op") for op in new_ops}
        kinds |= {op.get("op") for op in ops if op.get("op_id") in undone}
        if not kinds & ROSTER_OPS:
            return
        entries = list(self._entries)
        before, after = self._fold(self._speaker_ops, entries), self._fold(ops, entries)
        covered = sorted(self._included_entries)
        if any(e in after.excluded and e not in before.excluded for e in covered):
            self._warnings.add(ATTRIBUTION_MAY_LAG)
        if not kinds & _MOVING_OPS or all(
            before.assignments.get(e) == after.assignments.get(e) for e in covered
        ):
            return
        if self._child_failed or "context_rebase" in self._unavailable_kinds:
            # Nothing can re-derive the stored attribution; keep the evidence.
            self._warnings.add(ATTRIBUTION_MAY_LAG)
            return
        tracked = self._context_applied_evidence_ids
        if not tracked or (
            self._context_evidence_signature(tracked)
            == self._context_applied_evidence_signature
        ):
            # Baseline the evidence as the summary saw it (the old journal), so
            # the rebase sees the move; a pending untracked change is kept.
            ids = tuple(covered)
            self._context_applied_evidence_ids = ids
            self._context_applied_evidence_signature = self._context_evidence_signature(
                ids
            )
            self._context_applied_speaker_map = self._context_speaker_map(ids)
        self._annotation_dirty = True

    def _refilter_pending(self, ops: Sequence[Mapping]) -> None:
        """Hide removed lines from pass A and restore them on undo (lock held).

        With a document provider the effective projection owns the pending
        lines and already omits removed lines; this covers the journal-only
        path, rebuilding pending from every line not yet summarized.
        """
        if self._document_provider is not None:
            return
        hidden = set(self._fold(ops, list(self._entries)).excluded)
        self._pending_lines = [
            line
            for line in self._all_lines
            if line.text.strip()
            and line.entry_id not in self._included_entries
            and line.entry_id not in hidden
        ]
        self._pending_words = sum(
            len(line.text.split()) for line in self._pending_lines
        )
