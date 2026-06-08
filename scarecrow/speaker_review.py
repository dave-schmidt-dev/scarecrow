"""Interactive post-diarization speaker review.

After ``diarize_session()`` finishes but before summarization runs, this
module surfaces each detected cluster with a sample utterance so the user
can name (or rename) it. Mappings persist to ``<session>/speakers.json``
which ``label_events()`` reads in preference to the position-order
fallback.

The flow is stdin-based — same pattern as ``prompt_for_summary_review``
in ``summary_review.py`` — and only fires when stdin is a TTY. Non-TTY
runs (cron, headless pipelines) are a silent no-op.
"""

from __future__ import annotations

import sys
from pathlib import Path

from scarecrow.diarizer import (
    SpeakersInfo,
    extract_speaker_samples,
    find_speakers_note,
    save_speaker_overrides,
)

_SAMPLE_LIMIT_CHARS = 80
_MAX_SAMPLES = 2


def prompt_for_speaker_review(
    session_dir: Path,
    n_segments: int,
    events: list[dict],
    *,
    input_fn=input,
    output_fn=print,
) -> bool:
    """Walk the user through naming each detected speaker cluster.

    Returns True if at least one mapping was written, False if the prompt
    was skipped (no TTY, no diarization output, user aborted, or every
    cluster was left blank).

    ``input_fn`` and ``output_fn`` exist for tests — production callers
    pass nothing and get stdin/print.
    """
    if input_fn is input and not sys.stdin.isatty():
        return False

    samples = extract_speaker_samples(
        session_dir, n_segments, events, max_samples=_MAX_SAMPLES
    )
    if not samples:
        return False

    sorted_labels = sorted(samples.keys())
    prefill = _prefill_from_speakers_note(events, sorted_labels)

    output_fn("")
    output_fn("  Speaker review")
    output_fn("  " + "─" * 40)
    output_fn(
        f"  Diarization detected {len(sorted_labels)} speaker(s). "
        "Press Enter to accept a suggestion, or type a name. "
        "Empty + no suggestion = skip."
    )

    mappings: dict[str, str] = {}
    for i, label in enumerate(sorted_labels):
        data = samples[label]
        duration = data["duration_s"]
        sample_texts = data["samples"]
        suggestion = prefill.get(label, "")

        output_fn("")
        output_fn(
            f"  [{i + 1}/{len(sorted_labels)}] {label} — "
            f"{_format_duration(duration)} speaking"
        )
        if sample_texts:
            for text in sample_texts:
                output_fn(f'    "{_truncate(text, _SAMPLE_LIMIT_CHARS)}"')
        else:
            output_fn("    (no transcript text matched this cluster)")

        hint = f" [{suggestion}]" if suggestion else ""
        prompt = f"  Name{hint}: "
        try:
            entered = input_fn(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            output_fn("")
            output_fn("  Review aborted; using default cluster labels.")
            return bool(mappings) and _persist(session_dir, mappings, output_fn)

        name = entered or suggestion
        if name:
            mappings[label] = name

    if not mappings:
        return False
    return _persist(session_dir, mappings, output_fn)


def _persist(session_dir: Path, mappings: dict[str, str], output_fn) -> bool:
    save_speaker_overrides(session_dir, mappings)
    output_fn("")
    output_fn(
        f"  Saved {len(mappings)} speaker mapping(s) "
        f"to {session_dir.name}/speakers.json"
    )
    return True


def _prefill_from_speakers_note(
    events: list[dict], sorted_labels: list[str]
) -> dict[str, str]:
    """Pre-fill name suggestions from the most recent /sp note.

    sys names map to clusters by sorted label order — same convention
    ``_map_speaker_label`` uses, so the suggestion matches what would
    happen without the review pass. mic names are skipped because the
    mic side gets its name from the diarization sidecar's ``mic_speaker``
    field, not from cluster labels.
    """
    info = find_speakers_note(events) or SpeakersInfo()
    suggestions: dict[str, str] = {}
    for i, label in enumerate(sorted_labels):
        if i < len(info.sys_speakers):
            suggestions[label] = info.sys_speakers[i]
    return suggestions


def _format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = int(seconds) // 60
    rem = int(seconds) % 60
    return f"{minutes}m{rem:02d}s"


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"
