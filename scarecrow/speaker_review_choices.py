"""Recording-local names offered as explicit post-call review choices."""

from scarecrow.mic_speaker_defaults import (
    canonical_speaker_name,
    is_generic_speaker_name,
)


def named_choices(names):
    """Preserve first spelling, excluding duplicates and control/placeholder labels."""
    result, seen = [], set()
    for name in names:
        key = canonical_speaker_name(name)
        if (
            key is None
            or key in seen
            or key in {"skip", "speaker"}
            or key.startswith("speaker_")
            or is_generic_speaker_name(name)
        ):
            continue
        seen.add(key)
        result.append(" ".join(name.split()))
    return result


def recording_names(ctx):
    """Reuse confirmed recording names, never unaccepted voiceprint suggestions."""
    if ctx.projection is not None:
        names = [
            value.get("name")
            for field in ("effective_mapping", "entry_voice_overrides")
            for value in ctx.projection.get(field, {}).values()
            if isinstance(value, dict) and value.get("provenance") == "human"
        ]
        names.extend(
            row.get("speaker")
            for row in ctx.projection.get("effective_transcript", [])
            if "source_start" in row
            and "source_end" in row
            and row.get("parent_entry_id")
        )
    else:
        from scarecrow.diarizer import _load_segment_overrides, load_speaker_overrides

        names = list((load_speaker_overrides(ctx.session_dir) or {}).values())
        for segment in sorted({segment for segment, _ in ctx.pairs}):
            names.extend(
                (_load_segment_overrides(ctx.session_dir, segment) or {}).values()
            )
    return named_choices(names)
