"""Session name uniqueness shared by journal admission and roster resolution."""

from collections import Counter

from .mic_speaker_defaults import canonical_speaker_name


def named_speaker(state, name, *, excluding=None):
    """Resolve a display name to one current identity, never a generic fallback."""
    key = canonical_speaker_name(name)
    if key is None:
        return None
    matches = [
        sid
        for sid, info in state.speakers.items()
        if sid != excluding
        and (not info.get("default") or info.get("configured"))
        and canonical_speaker_name(info.get("name")) == key
    ]
    return min(
        matches,
        key=lambda sid: (not state.speakers[sid].get("human", False), sid),
        default=None,
    )


def reuse_named_detection(item, state, human_targets=()):
    """Reuse named identities under the journal lock; manual corrections win."""
    if item["op"] != "detect" or not item.get("name"):
        return
    target = state.speakers.get(item["speaker_id"], {})
    if target.get("human") and canonical_speaker_name(
        target.get("name")
    ) != canonical_speaker_name(item["name"]):
        item.pop("name")
        return
    existing = named_speaker(state, item["name"])
    if (
        existing is not None
        and existing != item["speaker_id"]
        and item["speaker_id"] in human_targets
    ):
        # A human separated this voice. Keep that decision and leave it unnamed
        # rather than borrowing a name already owned by a different person.
        item.pop("name")
        return
    if existing is not None:
        item["speaker_id"] = existing
        item["name"] = state.speakers[existing]["name"]


def configured_mic_id(members, source_default_names, canon):
    """Use the roster's existing person when it names the configured owner."""
    name = canonical_speaker_name(source_default_names.get("mic"))
    return next(
        (
            canon(member["id"])
            for member in members
            if name is not None and canonical_speaker_name(member["name"]) == name
        ),
        canon("ls:mic"),
    )


def validate_name_transition(before, after):
    """Refuse undo that introduces a collision; allow repairs of old journals."""

    def counts(state):
        return Counter(
            canonical_speaker_name(info.get("name"))
            for info in state.speakers.values()
            if not info.get("default") or info.get("configured")
        )

    prior = counts(before)
    for name, count in counts(after).items():
        if name is not None and count > 1 and count > prior[name]:
            raise ValueError(
                f"Undo would restore duplicate name {name}. "
                "Rename the other speaker first."
            )
