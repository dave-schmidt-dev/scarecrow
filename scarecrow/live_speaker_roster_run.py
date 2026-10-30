"""Resumable roster (Participants) half of the live speaker fold.

``fold_roster`` resolves every line to a roster member from the whole active
journal, scanning it about five times per fold. During a recording nearly every
write is a ``detect``, so a :class:`RosterRun` keeps what those scans derive
(member and placeholder detections, cluster keys, open-source candidates,
provisional ids, pins and bindings) and adds each appended ``detect`` to it.
Resolution and the speaker list stay one pass of dict lookups over the lines,
with the same rules as ``fold_roster``. ``fold_roster`` remains the single
full-fold definition; tests pin the two equal at every live write.

What a ``detect`` cannot change in place refolds instead: any other op (the
journal view's rule) and a ``detect`` on a human bind's picked line, whose
cluster decides the human-bind seeds a full fold reads before replaying splits.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from itertools import islice

from .live_speaker_assignments import MAX_LOG, TrackedAssignments
from .live_speaker_names import configured_mic_id
from .live_speaker_roster import (
    RosterFold,
    effective_bindings,
    is_open_source_detection,
    is_placeholder_id,
    member_resolver,
    source_priors,
)


class RosterRun:
    """``fold_roster``'s journal-derived state, extended one ``detect`` at a time.

    Each :meth:`resolve` returns assignments as a
    :class:`~scarecrow.live_speaker_assignments.TrackedAssignments` that logs
    the lines whose member changed since the previous resolve, so the bridge
    can send a delta.
    """

    def __init__(
        self,
        members: Sequence[Mapping[str, str]],
        active: Sequence[Mapping[str, object]],
        canon: Callable[[str], str],
        source_default_names: Mapping[str, str] | None = None,
    ) -> None:
        self.members = list(members)
        self.canon = canon
        self.by_name = {m["name"].casefold(): m["id"] for m in members}
        self.member_for = member_resolver(active, members, canon)
        self.source_default_names = dict(source_default_names or {})
        for op in active:
            if (
                "mic" in self.source_default_names
                and op.get("op") == "label"
                and canon(str(op.get("speaker_id"))) == canon("ls:mic")
            ):
                self.source_default_names["mic"] = str(op["name"])
        self.detected: dict[str, str] = {}
        self.placeholder_detected: dict[str, str] = {}
        self.placeholder_order: dict[str, int] = {}
        self.cluster_of: dict[str, str] = {}
        # Lines whose latest detect may be an open-source one; whether it is
        # depends on the line's source, so it is decided at resolve time.
        self.open_candidates: dict[str, Mapping[str, object]] = {}
        self.provisional_ids: set[str] = set()
        self.pinned: dict[str, str] = {}
        self.human_labels: set[str] = set()
        self.picked_entries: set[str] = set()
        for op in active:
            kind = op.get("op")
            if kind == "detect":
                self.apply_detect(op)
            elif kind == "assign":
                raw_speaker = op.get("speaker_id", "")
                if raw_speaker == "ls:mic" and self.source_default_names.get("mic"):
                    member = self.member_for(raw_speaker) or configured_mic_id(
                        members, self.source_default_names, self.canon
                    )
                else:
                    member = (
                        None
                        if is_placeholder_id(raw_speaker)
                        else self.member_for(raw_speaker)
                    )
                if member is not None:
                    self.pinned[str(op.get("entry_id", ""))] = member
            elif kind == "label":
                self.human_labels.add(canon(str(op.get("speaker_id", ""))))
            elif kind == "bind" and op.get("by") == "human":
                self.picked_entries.add(str(op.get("entry_id", "")))
        self.bound = effective_bindings(active, self.member_for)
        self.prior = source_priors(members)
        if "mic" in self.source_default_names and not any(
            member["home"] in ("mic", "any") for member in members
        ):
            self.prior["mic"] = configured_mic_id(
                members, self.source_default_names, self.canon
            )
        self.roster = tuple({**m, "color_index": i} for i, m in enumerate(members))
        self._assignments: dict[str, str] = {}
        self._resolved = False
        self._log: list[str] = []
        self._order: list[str] = []

    def can_apply(self, ops: Sequence[Mapping[str, object]]) -> bool:
        """Whether appended ``detect`` ops leave the human-bind seeds unchanged."""
        picked = self.picked_entries
        return not any(str(op.get("entry_id", "")) in picked for op in ops)

    def apply_detect(self, op: Mapping[str, object]) -> None:
        """Take one active ``detect`` op, in journal order (``fold_roster``'s scan)."""
        entry_id, raw_speaker = str(op.get("entry_id", "")), op.get("speaker_id", "")
        self.open_candidates.pop(entry_id, None)
        if is_placeholder_id(raw_speaker):
            self.placeholder_order.setdefault(
                str(raw_speaker), len(self.placeholder_order) + 1
            )
            self.placeholder_detected[entry_id] = str(raw_speaker)
            self.detected.pop(entry_id, None)
        else:
            member = self.member_for(raw_speaker)
            if member is not None:
                self.detected[entry_id] = member
            else:
                self.detected.pop(entry_id, None)
                if isinstance(raw_speaker, str) and op.get("open_source") is True:
                    self.open_candidates[entry_id] = op
            self.placeholder_detected.pop(entry_id, None)
        if isinstance(op.get("cluster"), str):
            self.cluster_of[entry_id] = str(op["cluster"])
        if op.get("provisional") is True:
            self.provisional_ids.add(self.canon(str(raw_speaker)))

    def _seeds(self, entry_source: Mapping[str, str]) -> set[str]:
        """``human_bind_seed_entries`` from the kept bindings and clusters."""
        return {
            str(entry_id)
            for (source, cluster), (_, by, entry_id) in self.bound.items()
            if by == "human"
            and isinstance(entry_id, str)
            and entry_source.get(entry_id) == source
            and self.cluster_of.get(entry_id) == cluster
        }

    def resolve(
        self,
        entry_list: Sequence[tuple[str, str]],
        old_assignments: Mapping[str, str],
        old_names: Mapping[str, str],
        excluded: Sequence[str],
    ) -> RosterFold:
        """``fold_roster`` of the kept journal state over ``entry_list``.

        Args:
            entry_list: The real lines in fold order (split parts in place).
            old_assignments: The open-set fold's speaker per line.
            old_names: Display name per open-set speaker id.
            excluded: Lines hidden by ``exclude`` ops.

        Returns:
            The roster fold, its assignments tracked against the previous call.
        """
        entry_source = dict(entry_list)
        open_entries = {
            entry_id
            for entry_id, op in self.open_candidates.items()
            if is_open_source_detection(op, self.members, entry_source)
        }
        pinned, bound, prior, by_name = (
            self.pinned,
            self.bound,
            self.prior,
            self.by_name,
        )
        detected, placeholders = self.detected, self.placeholder_detected
        cluster_of = self.cluster_of
        hidden = set(excluded)
        previous: dict[str, str] = {}
        assignments: dict[str, str] = {}
        human = self._seeds(entry_source)
        for entry_id, source in entry_list:
            key = (source, cluster_of[entry_id]) if entry_id in cluster_of else None
            member = pinned.get(entry_id)
            if member is not None:
                human.add(entry_id)
            elif key in bound:
                member = bound[key][0]
            else:
                name = old_names.get(old_assignments.get(entry_id, ""), "")
                member = (
                    placeholders.get(entry_id)
                    or detected.get(entry_id)
                    or (
                        old_assignments.get(entry_id)
                        if entry_id in open_entries
                        else None
                    )
                    or by_name.get(name.casefold())
                )
            member = member or previous.get(source) or prior.get(source, prior["sys"])
            assignments[entry_id] = member
            if entry_id not in hidden:
                previous[source] = member
        speakers = self._speakers(
            entry_list, assignments, hidden, open_entries, old_names
        )
        return RosterFold(
            self._track(assignments),
            speakers,
            self.roster,
            dict(prior),
            frozenset(human),
        )

    def _speakers(
        self,
        entry_list: Sequence[tuple[str, str]],
        assignments: Mapping[str, str],
        hidden: set[str],
        open_entries: set[str],
        old_names: Mapping[str, str],
    ) -> dict[str, dict[str, object]]:
        """Members, then visible placeholders, then visible named open speakers."""
        members = self.members
        speakers: dict[str, dict[str, object]] = {
            m["id"]: {
                "name": m["name"],
                "human": False,
                "color_index": index,
                "default": False,
                "provisional": False,
                "roster": True,
            }
            for index, m in enumerate(members)
        }
        visible_placeholders = {
            assignments[entry_id]
            for entry_id, _ in entry_list
            if entry_id not in hidden and is_placeholder_id(assignments[entry_id])
        }
        for speaker_id, number in self.placeholder_order.items():
            if speaker_id in visible_placeholders:
                speakers[speaker_id] = {
                    "name": f"Speaker {number}",
                    "human": False,
                    "color_index": len(members) + number - 1,
                    "default": True,
                    "provisional": False,
                    "roster": False,
                    "placeholder": True,
                }
        labels, provisional = self.human_labels, self.provisional_ids
        configured_id = configured_mic_id(
            members, self.source_default_names, self.canon
        )
        configured_assignment_visible = any(
            entry_id not in hidden and assignments[entry_id] == configured_id
            for entry_id, _ in entry_list
        )
        if (
            self.source_default_names.get("mic")
            and (
                not any(member["home"] in ("mic", "any") for member in members)
                or configured_assignment_visible
            )
            and configured_id not in {member["id"] for member in members}
        ):
            existing = speakers.get(configured_id)
            if existing is not None:
                existing["configured"] = True
            else:
                speakers[configured_id] = {
                    "name": old_names.get(
                        configured_id, self.source_default_names["mic"]
                    ),
                    "human": configured_id in labels,
                    "color_index": len(speakers),
                    "default": configured_id not in old_names,
                    "configured": True,
                    "provisional": configured_id in provisional
                    and configured_id not in labels,
                    "roster": False,
                }
        open_speakers = dict.fromkeys(
            assignments[entry_id]
            for entry_id, _ in entry_list
            if entry_id in open_entries and entry_id not in hidden
        )
        for speaker_id in open_speakers:
            if (
                speaker_id in speakers
                or is_placeholder_id(speaker_id)
                or speaker_id.startswith("ls:unknown:")
            ):
                continue
            name = old_names.get(speaker_id)
            if not name and speaker_id.startswith("ls:") and speaker_id[3:].isdigit():
                name = f"Speaker {int(speaker_id[3:])}"
            if not name:
                continue
            speakers[speaker_id] = {
                "name": name,
                "human": speaker_id in labels,
                "color_index": len(speakers),
                "default": speaker_id not in old_names,
                "provisional": speaker_id in provisional and speaker_id not in labels,
                "roster": False,
            }
        return speakers

    def _track(self, assignments: dict[str, str]) -> TrackedAssignments:
        """Log lines whose member changed since the last resolve; stamp the map."""
        if self._resolved:
            before = self._assignments
            self._log.extend(
                entry_id
                for entry_id, member in assignments.items()
                if before.get(entry_id) != member
            )
            if len(self._log) > MAX_LOG:  # a fresh log: the next frame goes full
                self._log = []
        self._resolved = True
        # New lines only ever join after every earlier one.
        self._order.extend(islice(assignments, len(self._order), None))
        self._assignments = assignments
        return TrackedAssignments(
            assignments, log=self._log, version=len(self._log), order=self._order
        )
