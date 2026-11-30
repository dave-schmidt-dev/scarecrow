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

from collections.abc import Callable, Mapping, Sequence

from scarecrow.live_speaker_changes import active_ops, canonicalizer
from scarecrow.live_speaker_roster import (
    ROSTER_OPS,
    active_members,
    effective_bindings,
    is_placeholder_id,
    member_resolver,
)

ATTRIBUTION_MAY_LAG = "attribution_may_lag"
_MOVING_OPS = frozenset({"roster", "bind"})


class LiveSummaryRosterMixin:
    """Journal-driven history and pending-line upkeep for the live scheduler."""

    def _name_index(self) -> tuple[dict[str, str], Callable[[str], str]]:
        """Return current labels and canonicalize named placeholders to members."""
        with self._lock:
            entries, ops = list(self._entries), list(self._speaker_ops)
        state = self._fold(ops, entries)
        names = {
            str(sid): str(info.get("name", sid))
            for sid, info in state.speakers.items()
            if isinstance(info, Mapping)
            and info.get("provisional") is not True
            and (
                info.get("human") is True
                or info.get("placeholder") is True
                or info.get("configured") is True
                or _is_automatic_library_name(info)
            )
        }

        active = active_ops(ops)
        base_canonical = canonicalizer(active)
        members = active_members(active)
        bindings = effective_bindings(
            active, member_resolver(active, members, base_canonical)
        )
        placeholder_members = {}
        for op in active:
            speaker_id, cluster = op.get("speaker_id"), op.get("cluster")
            if op.get("op") != "detect" or not is_placeholder_id(speaker_id):
                continue
            if not isinstance(cluster, str):
                continue
            parts = cluster.split(":")
            if len(parts) != 3 or parts[0] != "c":
                continue
            bound = bindings.get((parts[1], cluster))
            if bound is not None:
                placeholder_members[str(speaker_id)] = bound[0]

        # Items written before the roster keep source defaults (``ls:mic``);
        # each maps to the one member homed on that source, if exactly one,
        # unless the fold still names that id itself (a configured Mic owner
        # pinned to a line keeps ``ls:mic`` as their own identity).
        source_members = {}
        for source in ("mic", "sys"):
            if f"ls:{source}" in state.speakers:
                continue
            homed = [m["id"] for m in members if m.get("home") == source]
            if len(homed) == 1:
                source_members[f"ls:{source}"] = homed[0]

        def canonical(speaker_id: str) -> str:
            current = base_canonical(speaker_id)
            current = source_members.get(current, current)
            return placeholder_members.get(current, current)

        return names, canonical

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


def _is_automatic_library_name(info: Mapping) -> bool:
    """True for a folded non-default, non-human detected library name."""
    return (
        info.get("human") is not True
        and info.get("default") is False
        and bool(str(info.get("name", "")).strip())
    )
