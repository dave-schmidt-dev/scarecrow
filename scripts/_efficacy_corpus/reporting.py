"""Console report formatting shared by both modes."""

from __future__ import annotations

from .constants_models import EXPECTED_SPEECH, ClipResult


def _print_report(results: list[ClipResult], *, title: str) -> None:
    """Print the final summary report: totals, per-clip drain/hallucination
    counts, and sample hallucination fragments.

    Args:
        results: Per-clip transcription outcomes.
        title: Report heading (mode- and, for mode (b), streak-specific).
    """
    total_clips = len(results)
    per_label_counts: dict[str, int] = {}
    for r in results:
        per_label_counts[r.label] = per_label_counts.get(r.label, 0) + 1

    total_drained_buffers = sum(r.drained_buffer_count for r in results)
    total_skipped_buffers = sum(r.skipped_buffer_count for r in results)
    all_hallucinated = [(r, b) for r in results for b in r.hallucinated_buffers]

    print("\n" + "=" * 70)
    print(title)
    print("=" * 70)
    print(f"Total clips analyzed: {total_clips}")
    for label in sorted(per_label_counts):
        print(f"  {label}: {per_label_counts[label]}")
    print(f"\nTotal drained buffers analyzed: {total_drained_buffers}")
    if total_skipped_buffers:
        print(f"Total buffers skipped (daemon busy): {total_skipped_buffers}")

    print("\nPer-clip breakdown:")
    for r in results:
        frac = (
            f"{r.hallucinated_buffer_count}/{r.drained_buffer_count}"
            if r.drained_buffer_count
            else "0/0"
        )
        print(
            f"  {r.filename} ({r.label}): {r.drained_buffer_count} drained buffers, "
            f"{r.non_empty_buffer_count} non-empty, "
            f"{frac} hallucination fragments"
        )

    print(f"\nHallucination-fragment count: {len(all_hallucinated)}")
    if all_hallucinated:
        print("Sample hallucination fragments:")
        for r, b in all_hallucinated[:20]:
            text_preview = b.text[:80]
            print(
                f"  - {r.filename} buf[{b.index}] "
                f"({b.duration_seconds:.2f}s): {text_preview!r}"
            )
    else:
        print(
            "(no EXPECTED_SILENCE clip produced a non-empty drained-buffer transcript)"
        )

    speech_clips = [r for r in results if r.label == EXPECTED_SPEECH]
    if speech_clips:
        preserved = [r for r in speech_clips if r.speech_preserved]
        suppressed = [r for r in speech_clips if not r.speech_preserved]
        print(
            f"\nSpeech preservation (EXPECTED_SPEECH retention): "
            f"{len(preserved)}/{len(speech_clips)} clips had audio survive "
            "to submission"
        )
        # Retained-seconds / fraction per clip: the pass/fail boolean above
        # only trips on TOTAL suppression (see speech_preserved's
        # docstring) -- it can't see a lever that eats, say, half a
        # multi-utterance clip's audio while still submitting the rest.
        # These numbers are what A1.4/A1.5 need to threshold PARTIAL
        # speech loss, not just total loss. Plain arithmetic on data both
        # modes already collect (BufferResult.duration_seconds, set before
        # any daemon call) -- no WER pipeline required.
        print("  Per-clip retained audio:")
        for r in speech_clips:
            retained = r.submitted_audio_seconds
            frac = (retained / r.duration_seconds) if r.duration_seconds > 0 else 0.0
            print(
                f"    {r.filename}: {retained:.2f}s / {r.duration_seconds:.2f}s "
                f"retained ({frac:.0%})"
            )
        if suppressed:
            print(
                "  SUPPRESSED -- gate let ZERO audio through for these clips "
                "(possible real-speech loss):"
            )
            for r in suppressed:
                print(f"    - {r.filename}")


def _print_sweep_table(field_name: str, knob_totals: dict[object, int]) -> None:
    """Print the mode (b) knob-sweep summary table.

    Generalizes the original ``VAD_LOW_FLOOR_STREAK``-only table (Task
    A0.2, PM-4): the swept field's name becomes the column label, so the
    table reads correctly for any knob, not just the streak. Task C.5's
    A/B data and Task C.4's cross-check raw material -- the human
    orchestrator owns interpreting it, this just reports the numbers.

    Args:
        field_name: The swept ``Config`` field's name, used as the column
            label.
        knob_totals: Mapping of coerced knob value (e.g. ``2`` int or
            ``0.001`` float) to total hallucinated mic submissions across
            the whole corpus at that value.
    """
    print("\n" + "=" * 70)
    print(f"Mode (b) {field_name} sweep — hallucinated mic submissions")
    print("=" * 70)
    width = max(len(field_name), 10)
    print(f"{field_name:>{width}}  {'hallucinated submissions':>26}")
    for value in sorted(knob_totals):
        print(f"{value!s:>{width}}  {knob_totals[value]:>26}")
