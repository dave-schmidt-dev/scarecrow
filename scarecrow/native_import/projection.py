"""
Legacy transcript projection and canonical event-count accounting for NativeImportStore.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from pathlib import Path

from .models import _KNOWN_EVENT_KINDS, _canonical_event_json, _known_event_kind


class _ProjectionMixin:
    """
    Legacy transcript projection and canonical event-count accounting for
    NativeImportStore.
    """

    @staticmethod
    def _write_legacy_projection(
        path: Path, events: Iterable[dict[str, object]], session_dir: str
    ) -> None:
        """Materialize a deterministic legacy view without touching source bytes."""
        projected: list[dict[str, object]] = []
        max_elapsed = 0
        word_count = 0

        def elapsed(event: dict[str, object]) -> int:
            metadata = event.get("metadata")
            values = metadata if isinstance(metadata, dict) else {}
            raw = values.get("range_start_ms", values.get("capture_offset_ms", 0))
            return int(raw) // 1000 if isinstance(raw, str) and raw.isdecimal() else 0

        def timestamp(event: dict[str, object]) -> str:
            value = event.get("timestamp")
            return value if isinstance(value, str) else "1970-01-01T00:00:00Z"

        def end_elapsed(event: dict[str, object], start: int) -> int:
            metadata = event.get("metadata")
            values = metadata if isinstance(metadata, dict) else {}
            raw = values.get("range_end_ms")
            return (
                max(start, int(raw) // 1000)
                if isinstance(raw, str) and raw.isdecimal()
                else start
            )

        for event in events:
            kind = _known_event_kind(event.get("kind", event.get("type")))
            at = elapsed(event)
            max_elapsed = max(max_elapsed, end_elapsed(event, at))
            when = timestamp(event)
            text = event.get("text")
            if kind == "lifecycle":
                lifecycle = event.get("lifecycle_event")
                if lifecycle == "recording_started":
                    projected.append(
                        {
                            "type": "session_start",
                            "schema_version": 1,
                            "timestamp": when,
                            "session_dir": session_dir,
                        }
                    )
                elif lifecycle == "recording_stopped":
                    projected.append({"type": "session_end", "timestamp": when})
                elif lifecycle == "transcript_coverage_gap":
                    metadata = event.get("metadata")
                    values = metadata if isinstance(metadata, dict) else {}
                    start = values.get("range_start_ms", "unknown")
                    end = values.get("range_end_ms", "unknown")
                    projected.append(
                        {
                            "type": "note",
                            "tag": "NOTE",
                            "elapsed": at,
                            "timestamp": when,
                            "text": (
                                "Transcript coverage unavailable from "
                                f"{start}ms to {end}ms."
                            ),
                        }
                    )
                continue
            if kind == "transcript_segment" and isinstance(text, str) and text.strip():
                text = text.strip()
                word_count += len(text.split())
                projected.append(
                    {
                        "type": "transcript",
                        "elapsed": at,
                        "timestamp": when,
                        "text": text,
                        "source": "mic",
                    }
                )
            elif (
                kind in {"note", "context", "task"}
                and isinstance(text, str)
                and text.strip()
            ):
                text = text.strip()
                metadata = event.get("metadata")
                values = metadata if isinstance(metadata, dict) else {}
                if kind == "context" and values.get("key") == "recording_name":
                    slug = re.sub(
                        r"-+",
                        "-",
                        re.sub(r"[^a-z0-9-]", "", text.lower().replace(" ", "-")),
                    ).strip("-")[:60]
                    if slug:
                        projected.append(
                            {
                                "type": "session_renamed",
                                "timestamp": when,
                                "name": text,
                                "slug": slug,
                                "session_dir": session_dir,
                            }
                        )
                    continue
                tag = {"note": "NOTE", "context": "CONTEXT", "task": "TASK"}[kind]
                annotation_id = values.get("annotation_source_id", event.get("id"))
                annotation = (
                    annotation_id.strip() if isinstance(annotation_id, str) else ""
                )
                row: dict[str, object] = {
                    "type": "note",
                    "tag": tag,
                    "elapsed": at,
                    "timestamp": when,
                    "text": text,
                }
                if annotation:
                    row["annotation_id"] = annotation[:128]
                projected.append(row)
            elif kind == "speaker_hint":
                name = event.get("speaker_name")
                if (
                    isinstance(name, str)
                    and name.strip()
                    and all(c not in name for c in "\n\r:")
                ):
                    projected.append(
                        {
                            "type": "note",
                            "tag": "NOTE",
                            "elapsed": at,
                            "timestamp": when,
                            "text": f"Phone speaker hint: {name.strip()}",
                        }
                    )
        projected.append(
            {
                "type": "session_metrics",
                "elapsed": max_elapsed,
                "timestamp": "1970-01-01T00:00:00Z",
                "word_count": word_count,
            }
        )
        with path.open("wb") as handle:
            for row in projected:
                handle.write(_canonical_event_json(row) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())

    @staticmethod
    def _event_counts(path: Path) -> dict[str, int]:
        # Match ``ScarecrowEventsAsset.eventCounts`` so Python-authored
        # receipts have the exact shared-domain shape, including zero counts.
        counts: dict[str, int] = {kind: 0 for kind in sorted(_KNOWN_EVENT_KINDS)}
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                event = json.loads(line)
                kind = _known_event_kind(event.get("kind", event.get("type")))
                if kind is not None:
                    counts[kind] += 1
        return counts
