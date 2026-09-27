"""
Mode (b) per-knob-value execution and the CLI entrypoint that dispatches to mode (a) or
(b).
"""

from __future__ import annotations

import argparse
from pathlib import Path

from .constants_models import (
    DEFAULT_CORPUS_DIR,
    EXPECTED_SILENCE,
    LABELS_FILENAME,
    BufferResult,
    ClipResult,
    CorpusSchemaError,
)
from .corpus_loading import _read_wav_float32, check_corpus_schema, load_labeled_clips
from .daemon_mode_a import _check_daemon_ready, _decode_buffer, _run_mode_a
from .gated_replay import _build_gated_coordinator, _replay_clip_through_gate
from .knob_config import (
    _coerce_knob_value,
    _parse_knob_arg,
    _resolve_fresh_config_for_field,
    _resolve_knob_selection,
)
from .reporting import _print_report, _print_sweep_table


def run_mode_b_for_knob(
    corpus_dir: Path,
    resolved_labels: dict[str, str],
    field_name: str,
    raw_value: str,
    *,
    verbose: bool = False,
) -> list[ClipResult]:
    """Run mode (b) for one ``Config`` field/value pair across the corpus.

    Generalizes what was ``run_mode_b_for_streak`` (Task A0.2, PM-4):
    *field_name*/*raw_value* replace the hardcoded
    ``VAD_LOW_FLOOR_STREAK``/streak pair, so ANY scalar ``Config`` field
    can be swept, not just the low-floor-streak knob.

    Per clip: a FRESH ``BatchCoordinator`` (and fresh ``CorpusReplayMic``)
    is built -- corpus clips are independent recording sessions, so a
    coordinator's low-floor-streak accumulator / batch-window-start state
    must never carry over from one clip to the next (see
    ``_build_gated_coordinator``'s docstring). Only the resolved ``Config``
    (built once, fresh, via ``_resolve_fresh_config_for_field``) is shared
    across clips within one knob value's run -- ``Config`` is immutable
    data, not mutable session state.
    """
    cfg, coerced_value = _resolve_fresh_config_for_field(field_name, raw_value)

    print(
        f"\n--- mode (b): {field_name}={raw_value} "
        f"(cfg.{field_name}={getattr(cfg, field_name)!r}, "
        f"coerced={coerced_value!r}) ---"
    )

    results: list[ClipResult] = []
    for filename in sorted(resolved_labels):
        label = resolved_labels[filename]
        clip_path = corpus_dir / filename
        audio, sample_rate = _read_wav_float32(clip_path)
        duration_seconds = len(audio) / sample_rate if sample_rate else 0.0

        print(f"{filename}: label={label} duration={duration_seconds:.2f}s")

        coordinator, mic_submissions = _build_gated_coordinator(cfg)
        _replay_clip_through_gate(clip_path, cfg, coordinator)

        clip_result = ClipResult(
            filename=filename, label=label, duration_seconds=duration_seconds
        )
        for i, buf_audio in enumerate(mic_submissions):
            buf_duration = len(buf_audio) / cfg.SAMPLE_RATE
            text, skipped = _decode_buffer(buf_audio, cfg)
            buf_result = BufferResult(
                index=i, duration_seconds=buf_duration, text=text, skipped=skipped
            )
            clip_result.buffers.append(buf_result)

            preview = (
                text if verbose else (text[:80] + ("..." if len(text) > 80 else ""))
            )
            status = (
                "SKIPPED"
                if skipped
                else (
                    "HALLUCINATION"
                    if buf_result.non_empty and label == EXPECTED_SILENCE
                    else "ok"
                )
            )
            print(
                f"  sub[{i}] dur={buf_duration:.2f}s non_empty={buf_result.non_empty} "
                f"status={status} text={preview!r}"
            )

        results.append(clip_result)
        skipped_suffix = (
            f", {clip_result.skipped_buffer_count} skipped"
            if clip_result.skipped_buffer_count
            else ""
        )
        print(
            f"  -> {clip_result.drained_buffer_count} mic submissions, "
            f"{clip_result.non_empty_buffer_count} non-empty, "
            f"{clip_result.hallucinated_buffer_count} hallucination fragments"
            f"{skipped_suffix}"
        )
        print()

    return results


def main() -> None:
    """Parse args, validate the corpus, and run the selected mode's analysis."""
    parser = argparse.ArgumentParser(
        description=(
            "AEC hallucination-propensity measurement against the harvested "
            "corpus, via the resident speech daemon. Opt-in, not part of "
            "the hermetic test gate. Mode (a) (default): ungated raw "
            "baseline at the live pipeline's VAD-drain granularity. Mode "
            "(b): replays the corpus through the REAL VAD-gated batching "
            "pipeline (BatchCoordinator.poll_drain) and measures how many "
            "hallucination fragments survive the gate for one or more "
            "values of a swept Config field (--knob)."
        )
    )
    parser.add_argument(
        "--corpus-dir",
        type=Path,
        default=DEFAULT_CORPUS_DIR,
        help=f"Corpus directory (default: {DEFAULT_CORPUS_DIR})",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print full (untruncated) transcript text per drained buffer",
    )
    parser.add_argument(
        "--mode",
        choices=["a", "b"],
        default="a",
        help="a: ungated raw-propensity baseline (default). b: VAD-gated replay.",
    )
    knob_group = parser.add_mutually_exclusive_group()
    knob_group.add_argument(
        "--knob",
        type=_parse_knob_arg,
        default=None,
        metavar="FIELD=v1,v2,...",
        help=(
            "Mode (b) only: sweep any scalar scarecrow.config.Config field "
            "over one or more values (e.g. --knob "
            "VAD_LOW_FLOOR_STREAK=1,2,3 or --knob "
            "PDF_RENDER_TIMEOUT_SECONDS=0.001,1.0). Each value is coerced "
            "to the field's declared type (bool/int/float/str). More than "
            "one value prints a summary table. Defaults to "
            "VAD_LOW_FLOOR_STREAK at Config()'s own default when omitted "
            "and --streak/--sweep are not set."
        ),
    )
    knob_group.add_argument(
        "--streak",
        type=int,
        nargs="+",
        default=None,
        metavar="S",
        help=(
            "Deprecated alias for --knob VAD_LOW_FLOOR_STREAK=S1,S2,... -- "
            "one or more VAD_LOW_FLOOR_STREAK values to run against the "
            "corpus (e.g. --streak 1 2 3)."
        ),
    )
    knob_group.add_argument(
        "--sweep",
        action="store_true",
        help=(
            "Deprecated alias for --knob VAD_LOW_FLOOR_STREAK=1,2,3 "
            "(mode (b) convenience)."
        ),
    )
    args = parser.parse_args()

    corpus_dir: Path = args.corpus_dir
    labels_path = corpus_dir / LABELS_FILENAME
    if not labels_path.exists():
        print(f"ERROR: {labels_path} not found.")
        raise SystemExit(1)

    resolved_labels = load_labeled_clips(corpus_dir)

    try:
        check_corpus_schema(resolved_labels)
    except CorpusSchemaError as exc:
        print(f"ERROR: {exc}")
        raise SystemExit(1) from None

    from scarecrow.config import Config

    cfg = Config()

    print(f"Checking speech daemon readiness (model: {cfg.PARAKEET_MODEL})...")
    _check_daemon_ready(cfg)
    print("Daemon ready.\n")

    if args.mode == "a":
        results = _run_mode_a(corpus_dir, resolved_labels, cfg, verbose=args.verbose)
        _print_report(
            results,
            title=(
                "Mode (a) raw-propensity report (VAD-drain granularity, daemon route)"
            ),
        )
        return

    # mode == "b" -- resolve --knob, or the deprecated --streak/--sweep
    # aliases, down to a single (field_name, [raw value strings]) pair.
    field_name, raw_values = _resolve_knob_selection(
        knob=args.knob,
        streak=args.streak,
        sweep=args.sweep,
        default_streak=cfg.VAD_LOW_FLOOR_STREAK,
    )

    # Coerce (and thereby validate) every value UP FRONT, before any
    # corpus/replay/daemon work runs -- a typo in the Nth value of a sweep
    # must not waste an entire run on the first N-1 before failing.
    try:
        coerced_values = [_coerce_knob_value(field_name, v) for v in raw_values]
    except ValueError as exc:
        print(f"ERROR: {exc}")
        raise SystemExit(1) from None

    knob_totals: dict[object, int] = {}
    for raw_value, coerced_value in zip(raw_values, coerced_values, strict=True):
        # Type-validity was checked above; this catches RANGE-invalid values
        # that are type-valid but rejected by Config's own semantic
        # validators (e.g. VAD_LOW_FLOOR_STREAK=0 -- "must be a positive
        # integer") or by a broken/missing SCARECROW_<FIELD> env override
        # (_resolve_fresh_config_for_field's own round-trip assertion) --
        # same clean-ERROR-and-exit contract as the type-coercion loop
        # above, instead of an uncaught traceback mid-sweep.
        try:
            results = run_mode_b_for_knob(
                corpus_dir,
                resolved_labels,
                field_name,
                raw_value,
                verbose=args.verbose,
            )
        except (ValueError, AssertionError) as exc:
            print(f"ERROR: --knob {field_name}={raw_value!r}: {exc}")
            raise SystemExit(1) from None
        _print_report(
            results,
            title=f"Mode (b) VAD-gated report ({field_name}={raw_value})",
        )
        knob_totals[coerced_value] = sum(r.hallucinated_buffer_count for r in results)

    if len(raw_values) > 1:
        _print_sweep_table(field_name, knob_totals)
