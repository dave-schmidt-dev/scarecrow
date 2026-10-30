"""Closed-set speaker roster for the live speaker journal.

A ``roster`` op declares the meeting's participants (0 to 12 members). While the
latest non-undone roster op has members, covered sources fold closed to a member
or unmatched placeholder. Only validated saved-preference Mic detections with no
Mic/Any home stay open; ``speakers`` also lists visible named open speakers.
An empty roster, or one undone, returns the journal to open-set behavior.

Journaled shapes (``op``, ``op_id`` and ``ts`` as for every journal op):

* ``roster``: ``{members: [{id: "ls:<n>", name, home: mic|sys|any}]}``.
* ``bind``: ``{source, cluster, member, by: auto|human, entry_id?}`` maps a
  per-source voice cluster (the opaque ``cluster`` key a roster ``detect``
  carries) to a member; ``entry_id`` is the picked line and is required for
  ``by="human"``.
* ``exclude``: ``{entry_id}`` hides a transcript line; ``undo`` reverses it.
  Admission refuses a split child id (``<parent>~<k>``): remove the whole line.
  A child ``exclude`` already journaled still folds (it hides that part live).

At a full source pool, a line below cosine 0.30 from every cluster opens an
unbound placeholder voice (up to eight per source); a human bind can name that
voice later. Resolution per entry, strongest first: line-only human ``assign``,
latest human ``bind``, latest auto ``bind``, a placeholder ``detect`` speaker,
the member ``detect`` speaker, a casefolded name match of the entry's pre-roster
speaker, the previous same-source member, then the source prior. Placeholder ids
never resolve as roster members. Member ids from superseded roster ops resolve
to the current member with the same casefolded name.

A human ``bind`` of a cluster to a member displaces the other clusters of its
source that an auto ``bind`` holds on that member: they take the member the
picked cluster held just before (a swap). This is derived by replaying the
active ``bind`` ops in order (:func:`effective_bindings`), never journaled, so
undoing the pick restores every voice and a repeated pick of one line cannot
leave a stale displacement behind.

Provenance: only a line-only human ``assign`` and the ``entry_id`` of the
latest human ``bind`` of its own cluster are human. Every other entry, even one
relabeled by a human bind, stays automatic. ``fold`` exposes the human set as
``LiveSpeakerState.human_entries``. Only a validated ``open_source`` Mic
detection from a saved-preference recording stays open under a SYS-only roster;
covered Mic/Any sources and human picks still resolve closed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import NamedTuple

from .live_speaker_names import configured_mic_id
from .live_speaker_split import split_parent
from .mic_speaker_defaults import canonical_speaker_name

MAX_ROSTER_MEMBERS = 12
HOMES = ("mic", "sys", "any")
BIND_SOURCES = ("mic", "sys")
BIND_AUTHORS = ("auto", "human")
ROSTER_OPS = frozenset({"roster", "bind", "exclude"})
_ID_KEYS = ("speaker_id", "from_speaker_id", "into_speaker_id", "member")
# Ops that create or reshape speakers; a closed set rejects them at admission.
_OPEN_SET_ONLY = frozenset({"label", "merge"})
PROCESSING_REFUSAL = "Speaker changes are unavailable while the recording processes."


def placeholder_id(source: str, number: int) -> str:
    """Return the stable speaker id for one source's numbered placeholder."""
    if source not in BIND_SOURCES or number < 1:
        raise ValueError("placeholder needs a mic/sys source and positive number")
    return f"ls:voice:{source}:{number}"


def is_placeholder_id(speaker_id: object) -> bool:
    """True for a well-formed placeholder id, which can never be a member id."""
    if not isinstance(speaker_id, str):
        return False
    parts = speaker_id.split(":")
    return (
        len(parts) == 4
        and parts[:2] == ["ls", "voice"]
        and parts[2] in BIND_SOURCES
        and parts[3].isascii()
        and parts[3].isdigit()
        and int(parts[3]) > 0
    )


class RosterFold(NamedTuple):
    """Roster-mode half of the fold: assignments, speakers and provenance."""

    assignments: dict[str, str]
    speakers: dict[str, dict[str, object]]
    roster: tuple[dict[str, object], ...]
    prior: dict[str, str]
    human_entries: frozenset[str]


def validate_roster_fields(
    kind: str, op: Mapping[str, object], res: dict[str, object]
) -> None:
    """Validate the ``roster``, ``bind`` or ``exclude`` fields into ``res``."""
    from .live_speaker_labels import MAX_NAME_LENGTH, _check_str

    if kind == "exclude":
        res["entry_id"] = _check_str(op.get("entry_id"), "entry_id")
    elif kind == "bind":
        if op.get("source") not in BIND_SOURCES:
            raise ValueError("bind source must be 'mic' or 'sys'")
        if op.get("by") not in BIND_AUTHORS:
            raise ValueError("bind by must be 'auto' or 'human'")
        res["source"], res["by"] = op["source"], op["by"]
        res["cluster"] = _check_str(op.get("cluster"), "cluster")
        res["member"] = _check_member_id(_check_str(op.get("member"), "member"))
        if res["by"] == "human" or "entry_id" in op:
            res["entry_id"] = _check_str(op.get("entry_id"), "entry_id")
    else:
        members = op.get("members")
        if not isinstance(members, (list, tuple)):
            raise ValueError("members must be a list")
        if len(members) > MAX_ROSTER_MEMBERS:
            raise ValueError(f"a roster holds at most {MAX_ROSTER_MEMBERS} members")
        clean: list[dict[str, str]] = []
        for raw in members:
            if not isinstance(raw, Mapping) or set(raw) != {"id", "name", "home"}:
                raise ValueError("roster member needs exactly id, name and home")
            if raw["home"] not in HOMES:
                raise ValueError("roster home must be 'mic', 'sys' or 'any'")
            clean.append(
                {
                    "id": _check_member_id(_check_str(raw["id"], "member id")),
                    "name": _check_str(raw["name"], "name", MAX_NAME_LENGTH),
                    "home": raw["home"],
                }
            )
        if len({m["id"] for m in clean}) != len(clean) or len(
            {canonical_speaker_name(m["name"]) for m in clean}
        ) != len(clean):
            raise ValueError("roster member ids and names must be unique")
        res["members"] = clean


def _check_member_id(value: str) -> str:
    """Member ids are numeric ``ls:<n>`` so they never collide with ``ls:mic``."""
    number = value[3:] if value.startswith("ls:") else ""
    if not number.isascii() or not number.isdigit():
        raise ValueError("member id must look like 'ls:<n>'")
    return value


def members_of(op: Mapping[str, object]) -> list[dict[str, str]]:
    """Members of a ``roster`` op, tolerating ops that bypassed ``validate_op``."""
    raw_members = op.get("members") if op.get("op") == "roster" else None
    members = []
    for raw in raw_members if isinstance(raw_members, (list, tuple)) else ():
        if (
            isinstance(raw, Mapping)
            and isinstance(raw.get("id"), str)
            and isinstance(raw.get("name"), str)
            and raw["name"].strip()
        ):
            home = raw.get("home")
            members.append(
                {
                    "id": raw["id"],
                    "name": raw["name"],
                    "home": home if home in HOMES else "any",
                }
            )
    return members


def active_members(active: Sequence[Mapping[str, object]]) -> list[dict[str, str]]:
    """Members of the latest roster op in already reconciled (undo-applied) ops."""
    members: list[dict[str, str]] = []
    for op in active:
        if op.get("op") == "roster":
            members = members_of(op)
    return members


def member_resolver(
    active: Sequence[Mapping[str, object]],
    members: Sequence[Mapping[str, str]],
    canon: Callable[[str], str] | None = None,
) -> Callable[[object], str | None]:
    """Resolve historical roster ids to current ids by name and canonical id."""
    by_name = {m["name"].casefold(): m["id"] for m in members}
    historic: dict[str, str] = {}
    for op in active:
        if op.get("op") == "roster":
            historic.update({m["id"]: m["name"].casefold() for m in members_of(op)})
    canonicalize = canon if canon is not None else lambda value: value
    return lambda raw: by_name.get(historic.get(canonicalize(str(raw)), ""))


def current_members(ops: Sequence[Mapping[str, object]]) -> list[dict[str, str]]:
    """Members of the active roster in a raw journal; ``[]`` is open-set."""
    from .live_speaker_changes import reconciled_ops

    return active_members(reconciled_ops(ops))


def referenced_ids(op: Mapping[str, object]) -> list[str]:
    """Every speaker id an op names, including roster members and bind targets."""
    found = [op.get(key) for key in _ID_KEYS]
    found += [member["id"] for member in members_of(op)]
    return [value for value in found if isinstance(value, str)]


def roster_op_from_names(entries: Sequence[tuple[str, str]], ops) -> dict:
    """Build a normalized ``roster`` op from ``(name, home)`` pairs.

    Ids are fresh ``ls:<n>`` allocated after every id the journal ever named
    (``next_speaker_id`` also scans roster members). A name matching an
    existing labeled speaker still gets a fresh id; the fold maps the older
    speaker by name. An empty ``entries`` returns the journal to open-set.
    """
    from .live_speaker_labels import next_speaker_id, validate_op

    first = int(next_speaker_id(ops).partition(":")[2])
    return validate_op(
        {
            "op": "roster",
            "members": [
                {"id": f"ls:{first + index}", "name": name, "home": home}
                for index, (name, home) in enumerate(entries)
            ],
        }
    )


def check_admission(
    op: Mapping[str, object], state, ops, *, processing: bool = False
) -> None:
    """Reject ops a closed set (or a stale roster/bind) cannot take.

    While the recording processes (``processing``), every speaker and exclude
    op is refused before ``state`` or ``ops`` is read: post-stop consumers
    already hold the persisted lines.
    """
    if processing:
        raise ValueError(PROCESSING_REFUSAL)
    kind = op["op"]
    members = {member["id"] for member in state.roster}
    if kind == "roster":
        used = {sid for prior in ops for sid in referenced_ids(prior)}
        if used & {member["id"] for member in members_of(op)}:
            raise ValueError("roster member ids must be fresh")
    elif kind == "bind":
        if op["member"] not in members:
            raise ValueError("bind requires a current roster member")
    elif kind == "exclude":
        # Post-stop consumers hold whole persisted lines and never see a part.
        if split_parent(op["entry_id"]) is not None:
            raise ValueError(
                "A split part cannot be removed on its own. Rejoin the line to "
                "remove it."
            )
    elif members and kind in _OPEN_SET_ONLY:
        raise ValueError(f"{kind} is not allowed while a roster is active")
    elif members and kind == "assign" and op["speaker_id"] not in members:
        target = str(op["speaker_id"])
        speaker = state.speakers.get(target, {})
        if target != "ls:mic" or speaker.get("configured") is not True:
            raise ValueError("assign requires a roster member while a roster is active")


def excluded_entries(
    active: Sequence[Mapping[str, object]],
    splits: Mapping[str, Sequence[int]],
) -> tuple[str, ...]:
    """Entry ids hidden by non-undone ``exclude`` ops, split children included."""
    from .live_speaker_split import sub_entry_ids

    hidden: dict[str, None] = {}
    for op in active:
        if op.get("op") == "exclude":
            entry_id = str(op.get("entry_id", ""))
            hidden[entry_id] = None
            if entry_id in splits:
                hidden.update(dict.fromkeys(sub_entry_ids(entry_id, splits[entry_id])))
    return tuple(hidden)


def journal_excluded_ids(session_dir) -> frozenset[str]:
    """Whole-line entry ids hidden by a session journal's live ``exclude`` ops.

    For consumers that hold persisted lines (exports, summaries) rather than a
    fold; empty without a journal. Split children are not expanded: a
    persisted transcript keeps one entry per line.
    """
    from .live_speaker_changes import active_ops
    from .live_speaker_labels import read_ops

    return frozenset(excluded_entries(active_ops(read_ops(session_dir)[0]), {}))


def source_priors(members: Sequence[Mapping[str, str]]) -> dict[str, str]:
    """Member id each source falls back to: mic -> owner, sys -> first non-owner."""
    ids = [member["id"] for member in members]
    owner = next((m["id"] for m in members if m["home"] == "mic"), ids[0])
    guest = next((m["id"] for m in members if m["home"] == "sys"), None)
    if guest is None:
        guest = next((sid for sid in ids if sid != owner), owner)
    return {"mic": owner, "sys": guest}


def effective_bindings(
    active: Sequence[Mapping[str, object]],
    member_for: Callable[[object], str | None],
) -> dict[tuple[str, str], tuple[str, str, object]]:
    """``(source, cluster) -> (member, by, entry_id)`` from the active ``bind`` ops.

    A human bind beats any auto bind of its cluster, whenever either was
    journaled. Replaying in order, a human bind of a cluster to a member the
    cluster did not hold also moves every other cluster of the source that an
    auto bind holds on that member to the member the cluster held just before.
    ``member_for`` maps a bind's member id to a current member, or ``None``.
    """
    human: dict[tuple[str, str], tuple[str, object]] = {}
    auto: dict[tuple[str, str], str] = {}
    for op in active:
        member = member_for(op.get("member", "")) if op.get("op") == "bind" else None
        if member is None:
            continue
        key = (str(op.get("source", "")), str(op.get("cluster", "")))
        if op.get("by") != "human":
            auto[key] = member
            continue
        held = human[key][0] if key in human else auto.get(key)
        if held is not None and held != member:
            for other, bound in auto.items():
                if other[0] == key[0] and other not in human and bound == member:
                    auto[other] = held  # reassigning a value keeps iteration valid
        human[key] = (member, op.get("entry_id"))
    return {
        **{key: (member, "auto", None) for key, member in auto.items()},
        **{key: (member, "human", eid) for key, (member, eid) in human.items()},
    }


def human_bind_seed_entries(
    active: Sequence[Mapping[str, object]],
    members: Sequence[Mapping[str, str]],
    entry_sources: Mapping[str, str],
) -> frozenset[str]:
    """Current human-bind picks whose detect still names that source cluster."""
    member_for = member_resolver(active, members)
    bindings = effective_bindings(active, member_for)
    detected = {
        str(op.get("entry_id")): str(op.get("cluster"))
        for op in active
        if op.get("op") == "detect" and isinstance(op.get("cluster"), str)
    }
    return frozenset(
        str(entry_id)
        for (source, cluster), (member, by, entry_id) in bindings.items()
        if by == "human"
        and isinstance(entry_id, str)
        and entry_sources.get(entry_id) == source
        and detected.get(entry_id) == cluster
    )


def is_open_source_detection(
    op: Mapping[str, object],
    members: Sequence[Mapping[str, str]],
    entry_sources: Mapping[str, str],
) -> bool:
    """Whether a flagged detection belongs to uncovered Mic under a roster."""
    entry_id = str(op.get("entry_id", ""))
    source = entry_sources.get(entry_id)
    parent = split_parent(entry_id)
    if source is None and parent is not None:
        source = entry_sources.get(parent)
    return (
        op.get("op") == "detect"
        and op.get("open_source") is True
        and not isinstance(op.get("cluster"), str)
        and source == "mic"
        and bool(members)
        and not any(member["home"] in ("mic", "any") for member in members)
    )


def fold_roster(
    members: Sequence[Mapping[str, str]],
    active: Sequence[Mapping[str, object]],
    entry_list: Sequence[tuple[str, str]],
    old_assignments: Mapping[str, str],
    old_names: Mapping[str, str],
    canon: Callable[[str], str],
    excluded: Sequence[str],
    *,
    source_default_names: Mapping[str, str] | None = None,
) -> RosterFold:
    """Resolve every entry to a roster member (see the module docstring).

    ``old_assignments`` and ``old_names`` are the open-set fold's speaker per
    entry and display name per speaker id; they only feed the name match and
    never gate the roster evidence read from ``active`` directly.
    """
    by_name = {member["name"].casefold(): member["id"] for member in members}
    member_for = member_resolver(active, members, canon)
    entry_source = dict(entry_list)
    source_default_names = dict(source_default_names or {})
    if "mic" in source_default_names and canon("ls:mic") in old_names:
        source_default_names["mic"] = old_names[canon("ls:mic")]

    detected: dict[str, str] = {}
    open_detected_entries: set[str] = set()
    placeholder_detected: dict[str, str] = {}
    placeholder_order: dict[str, int] = {}
    cluster_of: dict[str, str] = {}
    pinned: dict[str, str] = {}
    for op in active:
        kind, entry_id = op.get("op"), str(op.get("entry_id", ""))
        if kind == "detect":
            open_detected_entries.discard(entry_id)
            raw_speaker = op.get("speaker_id", "")
            if is_placeholder_id(raw_speaker):
                placeholder_order.setdefault(
                    str(raw_speaker), len(placeholder_order) + 1
                )
                placeholder_detected[entry_id] = str(raw_speaker)
                detected.pop(entry_id, None)
            else:
                member = member_for(raw_speaker)
                if member is not None:
                    detected[entry_id] = member
                else:
                    detected.pop(entry_id, None)
                    if isinstance(raw_speaker, str) and is_open_source_detection(
                        op, members, entry_source
                    ):
                        open_detected_entries.add(entry_id)
                placeholder_detected.pop(entry_id, None)
            if isinstance(op.get("cluster"), str):
                cluster_of[entry_id] = str(op["cluster"])
        elif kind == "assign":
            raw_speaker = op.get("speaker_id", "")
            if raw_speaker == "ls:mic" and source_default_names.get("mic"):
                pinned[entry_id] = member_for(raw_speaker) or configured_mic_id(
                    members, source_default_names, canon
                )
            elif not is_placeholder_id(raw_speaker):
                member = member_for(raw_speaker)
                if member is not None:
                    pinned[entry_id] = member
    bound = effective_bindings(active, member_for)

    prior = source_priors(members)
    if "mic" in source_default_names and not any(
        member["home"] in ("mic", "any") for member in members
    ):
        prior["mic"] = configured_mic_id(members, source_default_names, canon)
    hidden = set(excluded)
    previous: dict[str, str] = {}
    assignments: dict[str, str] = {}
    human: set[str] = set(human_bind_seed_entries(active, members, dict(entry_list)))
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
                placeholder_detected.get(entry_id)
                or detected.get(entry_id)
                or (
                    old_assignments.get(entry_id)
                    if entry_id in open_detected_entries
                    else None
                )
                or by_name.get(name.casefold())
            )
        member = member or previous.get(source) or prior.get(source, prior["sys"])
        assignments[entry_id] = member
        if entry_id not in hidden:
            previous[source] = member

    roster = tuple({**m, "color_index": index} for index, m in enumerate(members))
    speakers = {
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
    for speaker_id, number in placeholder_order.items():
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
    human_labels = {
        canon(str(op.get("speaker_id", ""))) for op in active if op.get("op") == "label"
    }
    provisional_ids = {
        canon(str(op.get("speaker_id", "")))
        for op in active
        if op.get("op") == "detect" and op.get("provisional") is True
    }
    configured_id = configured_mic_id(members, source_default_names, canon)
    configured_assignment_visible = any(
        entry_id not in hidden and assignments[entry_id] == configured_id
        for entry_id, _ in entry_list
    )
    if (
        source_default_names.get("mic")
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
                "name": old_names.get(configured_id, source_default_names["mic"]),
                "human": configured_id in human_labels,
                "color_index": len(speakers),
                "default": configured_id not in old_names,
                "configured": True,
                "provisional": configured_id in provisional_ids
                and configured_id not in human_labels,
                "roster": False,
            }
    open_speakers = dict.fromkeys(
        assignments[entry_id]
        for entry_id, _ in entry_list
        if entry_id in open_detected_entries
        and entry_id in assignments
        and entry_id not in hidden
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
            "human": speaker_id in human_labels,
            "color_index": len(speakers),
            "default": speaker_id not in old_names,
            "provisional": (
                speaker_id in provisional_ids and speaker_id not in human_labels
            ),
            "roster": False,
        }
    return RosterFold(assignments, speakers, roster, prior, frozenset(human))
