#!/usr/bin/env python3
"""Agenda coverage tuning benchmark: evaluate match quality and thresholds.

Loads synthetic agenda fixtures, sends transcript batches through the real
``SpawnedChild`` using ``Request`` and ``SCARECROW_LIVE_SUMMARY_GGUF``, and
writes ``results.json`` with precision, recall, trap hits, and per-request
seconds across ``(2, 3, 4) x (10, 20, 30)`` thresholds.

Usage:
    python3 benchmarks/agenda_coverage_bench.py --help
    python3 benchmarks/agenda_coverage_bench.py \\
        --fixtures tests/fixtures/agenda \\
        --out .logs/agenda-coverage/results.json
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections.abc import Sequence
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scarecrow.agenda_coverage import (  # noqa: E402
    BATCH_BYTES,
    MAX_BATCH_LINES,
    build_request,
    item_state,
    line_seconds,
    output_schema,
    parse_matches,
)
from scarecrow.live_summary_requests import Request  # noqa: E402
from scarecrow.live_summary_sections import format_stamp  # noqa: E402

LINE_THRESHOLDS = (2, 3, 4)
SECOND_THRESHOLDS = (10, 20, 30)
DEFAULT_FIXTURES_DIR = PROJECT_ROOT / "tests" / "fixtures" / "agenda"
DEFAULT_OUT = PROJECT_ROOT / ".logs" / "agenda-coverage" / "results.json"


def resolve_fixture_paths(raw_fixtures: Sequence[str]) -> list[Path]:
    """Expand CLI ``--fixtures`` arguments into sorted JSON fixture paths."""
    paths: list[Path] = []
    for raw in raw_fixtures:
        for token in raw.split(","):
            cleaned = token.strip()
            if not cleaned:
                continue
            candidate = Path(cleaned)
            if candidate.is_dir():
                found = sorted(candidate.glob("*.json"))
                if not found:
                    raise FileNotFoundError(
                        f"no JSON fixtures found in directory: {candidate}"
                    )
                paths.extend(found)
            elif candidate.is_file():
                paths.append(candidate)
            else:
                raise FileNotFoundError(f"fixture path not found: {candidate}")
    if not paths:
        raise FileNotFoundError("no fixture paths resolved")
    return paths


def resolve_out_path(raw_out: Path) -> Path:
    """Resolve ``--out`` to a ``results.json`` file path."""
    if raw_out.suffix.lower() == ".json":
        return raw_out
    return raw_out / "results.json"


def _line_duration(raw_line: dict[str, object]) -> float:
    """Derive spoken duration from word spans or explicit ``duration``."""
    words = raw_line.get("words")
    if isinstance(words, list) and words:
        first, last = words[0], words[-1]
        if (
            isinstance(first, list)
            and isinstance(last, list)
            and len(first) >= 2
            and len(last) >= 2
        ):
            start = float(first[0])
            end = float(last[1])
            if math.isfinite(start) and math.isfinite(end) and end >= start:
                return round(end - start, 3)
    raw_duration = raw_line.get("duration", 0.0)
    if isinstance(raw_duration, (int, float)) and not isinstance(raw_duration, bool):
        return max(0.0, float(raw_duration))
    return 0.0


def load_fixture(path: Path) -> dict[str, object]:
    """Load one synthetic agenda fixture JSON into normalized tuples."""
    data = json.loads(path.read_text(encoding="utf-8"))
    items = [
        (str(entry["item_id"]), str(entry["text"])) for entry in data.get("items", [])
    ]
    lines = [
        (
            str(entry["entry_id"]),
            float(entry.get("elapsed", 0.0)),
            str(entry["text"]),
            _line_duration(entry),
        )
        for entry in data.get("lines", [])
    ]
    truth = {
        str(item_id): [str(eid) for eid in entry_ids]
        for item_id, entry_ids in data.get("truth", {}).items()
    }
    trap_item_ids = [str(item_id) for item_id in data.get("trap_item_ids", [])]
    return {
        "name": path.stem,
        "path": str(path),
        "meeting_id": str(data.get("meeting_id", path.stem)),
        "items": items,
        "lines": lines,
        "truth": truth,
        "trap_item_ids": trap_item_ids,
    }


def split_fixture_batches(
    lines: Sequence[tuple[str, float, str, float]],
) -> list[list[tuple[str, float, str, float]]]:
    """Partition *lines* into batches honoring ``MAX_BATCH_LINES`` and ``BATCH_BYTES``."""
    batches: list[list[tuple[str, float, str, float]]] = []
    current: list[tuple[str, float, str, float]] = []
    used_bytes = 0
    for line in lines:
        _, elapsed, text, _ = line
        idx = len(current) + 1
        rendered = (
            f"[{idx}] {format_stamp(elapsed)} {' '.join(text.splitlines()).strip()}"
        )
        encoded_len = len(rendered.encode("utf-8"))
        sep = 1 if current else 0
        if current and (
            len(current) >= MAX_BATCH_LINES
            or used_bytes + sep + encoded_len > BATCH_BYTES
        ):
            batches.append(current)
            current = [line]
            idx = 1
            rendered = (
                f"[1] {format_stamp(elapsed)} {' '.join(text.splitlines()).strip()}"
            )
            used_bytes = min(BATCH_BYTES, len(rendered.encode("utf-8")))
        else:
            current.append(line)
            used_bytes += sep + encoded_len
    if current:
        batches.append(current)
    return batches


def _percentile(values: Sequence[float], q: float) -> float | None:
    """Compute linear-interpolated percentile in pure Python."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 4)
    pos = (len(ordered) - 1) * (q / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(ordered[lo], 4)
    frac = pos - lo
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac, 4)


def _summarize_seconds(values: Sequence[float]) -> dict[str, float | int | None]:
    """Return summary statistics for per-request durations."""
    if not values:
        return {
            "count": 0,
            "min": None,
            "p50": None,
            "p95": None,
            "max": None,
            "mean": None,
        }
    return {
        "count": len(values),
        "min": round(min(values), 4),
        "p50": _percentile(values, 50.0),
        "p95": _percentile(values, 95.0),
        "max": round(max(values), 4),
        "mean": round(sum(values) / len(values), 4),
    }


def _evaluate_grid(
    fixture_records: Sequence[dict[str, object]],
) -> list[dict[str, object]]:
    """Evaluate precision, recall, and trap hits over the threshold grid."""
    grid: list[dict[str, object]] = []
    for min_lines in LINE_THRESHOLDS:
        for min_seconds in SECOND_THRESHOLDS:
            tp = fp = fn = trap_hits = trap_mentions = 0
            for record in fixture_records:
                truth: dict[str, list[str]] = record["truth"]  # type: ignore[assignment]
                traps: set[str] = set(record["trap_item_ids"])  # type: ignore[arg-type]
                stats: dict[str, tuple[int, float]] = record["item_stats"]  # type: ignore[assignment]
                for item_id, expected_lines in truth.items():
                    count, secs = stats.get(item_id, (0, 0.0))
                    predicted = (
                        item_state(secs, count, min_lines, min_seconds) == "discussed"
                    )
                    actual = bool(expected_lines)
                    if predicted and actual:
                        tp += 1
                    elif predicted and not actual:
                        fp += 1
                    elif not predicted and actual:
                        fn += 1
                for item_id in traps:
                    count, secs = stats.get(item_id, (0, 0.0))
                    if count >= 1:
                        trap_mentions += 1
                    if item_state(secs, count, min_lines, min_seconds) == "discussed":
                        trap_hits += 1
            precision = round(tp / (tp + fp), 4) if (tp + fp) else 1.0
            recall = round(tp / (tp + fn), 4) if (tp + fn) else 1.0
            grid.append(
                {
                    "min_lines": min_lines,
                    "min_seconds": min_seconds,
                    "precision": precision,
                    "recall": recall,
                    "trap_hits": trap_hits,
                    "trap_mentions": trap_mentions,
                    "tp": tp,
                    "fp": fp,
                    "fn": fn,
                }
            )
    return grid


def run_on_child(
    fixtures: Sequence[dict[str, object]],
    child: object,
    *,
    timeout: float = 120.0,
    max_tokens: int = 1024,
) -> dict[str, object]:
    """Run all fixture batches through *child* and compute grid metrics."""
    schema = output_schema()
    request_seconds: list[float] = []
    fixture_records: list[dict[str, object]] = []
    total_batches = 0
    invalid_batches = 0
    line_tp = line_fp = line_fn = 0

    ready_at: list[float] = []
    if hasattr(child, "on_ready"):
        child.on_ready = lambda: ready_at.append(time.monotonic())

    for fixture in fixtures:
        items: list[tuple[str, str]] = fixture["items"]  # type: ignore[assignment]
        lines: list[tuple[str, float, str, float]] = fixture["lines"]  # type: ignore[assignment]
        truth: dict[str, list[str]] = fixture["truth"]  # type: ignore[assignment]
        line_by_id = {line[0]: line for line in lines}
        batches = split_fixture_batches(lines)
        claimed_entries: set[str] = set()
        matched_by_item: dict[str, list[str]] = {}
        fixture_durations: list[float] = []

        for batch in batches:
            total_batches += 1
            system, prompt, item_map, line_map = build_request(items, batch)
            request = Request(
                system=system,
                prompt=prompt,
                schema=schema,
                max_tokens=max_tokens,
                kind="agenda",
            )
            ready_at.clear()
            started = time.monotonic()
            raw = child.generate_request(request, timeout=timeout)
            finished = time.monotonic()
            gen_start = ready_at[-1] if ready_at else started
            elapsed = round(max(0.0, finished - gen_start), 4)
            request_seconds.append(elapsed)
            fixture_durations.append(elapsed)

            metadata = getattr(child, "last_completion_metadata", None) or {}
            finish_reason = metadata.get("finish_reason")
            parsed = parse_matches(raw, finish_reason, item_map, line_map)
            if parsed is None:
                invalid_batches += 1
                continue
            for item_id, entry_ids in parsed.items():
                fresh = [eid for eid in entry_ids if eid not in claimed_entries]
                if not fresh:
                    continue
                claimed_entries.update(fresh)
                matched_by_item.setdefault(item_id, []).extend(fresh)

        item_stats: dict[str, tuple[int, float]] = {}
        for item_id, entry_ids in matched_by_item.items():
            secs = round(
                sum(
                    line_seconds(line_by_id[eid])
                    for eid in entry_ids
                    if eid in line_by_id
                ),
                3,
            )
            item_stats[item_id] = (len(entry_ids), secs)

        for item_id, expected_ids in truth.items():
            expected_set = set(expected_ids)
            predicted_set = set(matched_by_item.get(item_id, ()))
            line_tp += len(expected_set & predicted_set)
            line_fp += len(predicted_set - expected_set)
            line_fn += len(expected_set - predicted_set)
        for trap_id in fixture["trap_item_ids"]:  # type: ignore[attr-defined]
            line_fp += len(matched_by_item.get(trap_id, ()))

        fixture_records.append(
            {
                "name": fixture["name"],
                "meeting_id": fixture["meeting_id"],
                "batches": len(batches),
                "request_seconds": fixture_durations,
                "matched_by_item": matched_by_item,
                "item_stats": item_stats,
                "truth": truth,
                "trap_item_ids": fixture["trap_item_ids"],
            }
        )

    line_precision = (
        round(line_tp / (line_tp + line_fp), 4) if (line_tp + line_fp) else 1.0
    )
    line_recall = (
        round(line_tp / (line_tp + line_fn), 4) if (line_tp + line_fn) else 1.0
    )
    return {
        "fixtures": [
            {
                "name": record["name"],
                "meeting_id": record["meeting_id"],
                "batches": record["batches"],
                "request_seconds": record["request_seconds"],
                "matched_by_item": record["matched_by_item"],
                "item_stats": {
                    item_id: {"lines": count, "seconds": secs}
                    for item_id, (count, secs) in record["item_stats"].items()  # type: ignore[attr-defined]
                },
            }
            for record in fixture_records
        ],
        "total_batches": total_batches,
        "invalid_batches": invalid_batches,
        "line_precision": line_precision,
        "line_recall": line_recall,
        "request_seconds": request_seconds,
        "request_seconds_summary": _summarize_seconds(request_seconds),
        "thresholds": _evaluate_grid(fixture_records),
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point: run agenda coverage benchmark and write ``results.json``."""
    parser = argparse.ArgumentParser(
        description="Benchmark agenda coverage matching against synthetic fixtures."
    )
    parser.add_argument(
        "--fixtures",
        nargs="+",
        default=[str(DEFAULT_FIXTURES_DIR)],
        help="Fixture JSON files or directories (default: tests/fixtures/agenda).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help="Output results.json path or directory.",
    )
    parser.add_argument(
        "--gguf",
        type=Path,
        default=None,
        help="Optional GGUF override; defaults to SCARECROW_LIVE_SUMMARY_GGUF.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="Per-batch child generation timeout in seconds.",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=1024,
        help="Maximum completion tokens per batch request.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    from scarecrow.config import Config
    from scarecrow.live_summary_child import SpawnedChild

    gguf_path = args.gguf if args.gguf is not None else Config().LIVE_SUMMARY_GGUF
    fixture_paths = resolve_fixture_paths(args.fixtures)
    fixtures = [load_fixture(path) for path in fixture_paths]
    out_path = resolve_out_path(args.out)

    child = SpawnedChild(gguf_path)
    try:
        results = run_on_child(
            fixtures,
            child,
            timeout=args.timeout,
            max_tokens=args.max_tokens,
        )
    finally:
        child.terminate_and_reap()
        child.close()

    results["gguf"] = str(gguf_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {out_path} ({results['total_batches']} batches)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
