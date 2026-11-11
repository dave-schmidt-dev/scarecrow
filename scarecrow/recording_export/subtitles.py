"""Fail-closed subtitles on one exact raw archive asset, never elapsed time."""

from __future__ import annotations

import hashlib
import html
import json
import math
from itertools import pairwise
from pathlib import Path

from scarecrow.poststop_speaker_reconciliation import qualified_archive_turns
from scarecrow.recording_document import DocumentValidationError, _read_file_safe
from scarecrow.recording_document_io import parse_source_entries
from scarecrow.session_layout import SPEAKER_OPS
from scarecrow.source_sample_clock import canonical_digest


class SubtitleUnavailableError(DocumentValidationError):
    """A bounded explanatory code; other canonical export formats remain usable."""

    def __init__(self, code: str, detail: str):
        self.code = code
        super().__init__(f"{code}: {detail}")


def _refuse(code, detail):
    raise SubtitleUnavailableError(code, detail)


def _words(raw, original):
    if not isinstance(raw, list) or not raw or len(raw) > 65536:
        _refuse(
            "subtitle_words_unavailable", "Finite original word timing is required."
        )
    result, previous = [], 0.0
    for item in raw:
        if isinstance(item, dict) and set(item) == {"start", "end", "text"}:
            start, end, text = item["start"], item["end"], item["text"]
        elif isinstance(item, list) and len(item) == 3:
            start, end, text = item
        else:
            _refuse("subtitle_words_invalid", "Malformed word interval.")
        if (
            type(start) not in (int, float)
            or type(end) not in (int, float)
            or not math.isfinite(start)
            or not math.isfinite(end)
            or not 0 <= previous <= start < end
            or not isinstance(text, str)
            or not text.strip()
        ):
            _refuse(
                "subtitle_words_invalid",
                "Word intervals must be finite and nonoverlapping.",
            )
        result.append((float(start), float(end), text))
        previous = float(end)
    if " ".join(word[2] for word in result) != " ".join(original.split()):
        _refuse(
            "subtitle_alignment_unavailable",
            "Original words do not reconstruct the source text.",
        )
    return result


def _splits(session, entries):
    from scarecrow.live_speaker_labels import (
        fold,
        speaker_entries,
        validate_op,
    )

    path = SPEAKER_OPS.at(session)
    if not path.exists() and not path.is_symlink():
        return {}
    raw = _read_file_safe(path, max_bytes=2 * 1024 * 1024)
    ops = []
    for line in raw.splitlines():
        if line.strip():
            if len(line) > 16384:
                _refuse(
                    "subtitle_split_unavailable", "Split journal exceeds its row bound."
                )
            ops.append(validate_op(json.loads(line)))
    return fold(ops, speaker_entries(entries)).splits


def _selected_words(row, parent, words, splits):
    if row.get("is_modified") or (
        row.get("text") != row.get("original_text", row.get("text"))
        and not row.get("parent_entry_id")
    ):
        _refuse(
            "subtitle_edit_alignment_unavailable",
            "Edited text has no qualified word alignment.",
        )
    if row.get("parent_entry_id"):
        bounds = splits.get(parent.entry_id)
        identity = row.get("entry_id", "")
        prefix = parent.entry_id + "~"
        if (
            not isinstance(bounds, (list, tuple))
            or not bounds
            or not identity.startswith(prefix)
            or not identity[len(prefix) :].isdecimal()
            or any(
                type(index) is not int or not 0 < index < len(words) for index in bounds
            )
            or any(left >= right for left, right in pairwise(bounds))
        ):
            _refuse(
                "subtitle_split_unavailable",
                "Exact durable split word indices are required.",
            )
        index = int(identity[len(prefix) :])
        offsets = [0, *bounds, len(words)]
        if not 1 <= index < len(offsets):
            _refuse(
                "subtitle_split_unavailable",
                "Split identity does not match its word range.",
            )
        selected = words[offsets[index - 1] : offsets[index]]
    else:
        selected = words
    text = row.get("text")
    if not isinstance(text, str) or " ".join(text.split()) != " ".join(
        word[2] for word in selected
    ):
        _refuse(
            "subtitle_edit_alignment_unavailable",
            "Effective text has no exact original word range.",
        )
    return selected


def qualify_subtitles(session_dir, snapshot, *, speakers=True):
    """Bind effective rows/splits to C's durable original turns and one raw asset.

    Mixed sources and multiple assets are refused: exported audio currently
    consists of separate channel/segment files, with no qualified joined clock.
    Unknown spans, filtered epochs and AEC cannot authorize a subtitle cue.
    """
    session = Path(session_dir)
    rows = [
        row
        for row in snapshot["effective_transcript"]
        if not any(
            row.get(flag) for flag in ("is_deleted", "is_hidden", "split_hidden")
        )
        and isinstance(row.get("text"), str)
        and row["text"].strip()
    ]
    if not rows or len(rows) > 10000:
        _refuse(
            "subtitle_transcript_unavailable",
            "A bounded nonempty transcript is required.",
        )
    raw = _read_file_safe(session / "transcript.jsonl")
    if hashlib.sha256(raw).hexdigest() != snapshot["source_digest"]:
        _refuse("subtitle_source_changed", "The original transcript changed.")
    _, entries = parse_source_entries(raw)
    originals = {
        entry.entry_id: entry for entry in entries if entry.entry_type == "transcript"
    }
    evidence = qualified_archive_turns(session, snapshot["recording_id"], entries)
    splits = _splits(session, entries)
    raw_lines = raw.splitlines()
    cues, clocks, sources = [], set(), set()
    for row in rows:
        parent_id = row.get("parent_entry_id", row.get("entry_id"))
        parent = originals.get(parent_id)
        if parent is None or row.get("source_digest") != parent.source_digest:
            _refuse(
                "subtitle_source_unbound",
                "Effective row is not bound to its original source.",
            )
        if (
            snapshot.get("text_edit_mapping", {})
            .get(parent_id, {})
            .get("alignment_supported")
            is False
        ):
            _refuse(
                "subtitle_edit_alignment_unavailable",
                "Edited text has no qualified word alignment.",
            )
        proof = evidence["qualified"].get(parent_id)
        if proof is None:
            reason = evidence["unavailable"].get(
                parent_id, evidence.get("reason", "missing_durable_turn_map")
            )
            _refuse(
                "subtitle_archive_unavailable",
                f"Qualified raw archive timing is unavailable ({reason}).",
            )
        partitions = proof.get("partitions", [])
        if len(partitions) != 1:
            _refuse(
                "subtitle_archive_gap",
                "A cue cannot cross unknown or gapped source intervals.",
            )
        partition = partitions[0]
        context = partition["context"]
        sources.add(context["source"])
        clocks.add(
            (context["source"], context["audio_asset_id"], context["sample_rate"])
        )
        if len(sources) != 1:
            _refuse(
                "subtitle_mixed_sources",
                "Export subtitles for one raw source; no aligned mix is qualified.",
            )
        if len(clocks) != 1:
            _refuse(
                "subtitle_multiple_assets",
                "Separate audio segments have no qualified joined export clock.",
            )
        original = json.loads(raw_lines[parent.line_index])
        words = _words(original.get("words"), parent.original_text or parent.text)
        words = _selected_words(row, parent, words, splits)
        rate = context["sample_rate"]
        duration = (partition["end_frame"] - partition["start_frame"]) / rate
        if words[-1][1] > duration:
            _refuse(
                "subtitle_word_outside_archive",
                "Word timing exceeds its proven raw archive interval.",
            )
        origin = partition["start_frame"] / rate
        start, end = origin + words[0][0], origin + words[-1][1]
        start_ms, end_ms = math.floor(start * 1000), math.ceil(end * 1000)
        if not 0 <= start_ms < end_ms < 100 * 3600 * 1000:
            _refuse(
                "subtitle_clock_invalid",
                "Subtitle times exceed the supported millisecond clock.",
            )
        text = " ".join(row["text"].split())
        if speakers and row.get("speaker"):
            text = str(row["speaker"]) + ": " + text
        if any(ord(char) < 32 or ord(char) == 127 for char in text):
            _refuse(
                "subtitle_text_invalid", "Subtitle text contains control characters."
            )
        cues.append({"start_ms": start_ms, "end_ms": end_ms, "text": text})
    cues.sort(key=lambda cue: (cue["start_ms"], cue["end_ms"]))
    if any(left["end_ms"] > right["start_ms"] for left, right in pairwise(cues)):
        _refuse("subtitle_cue_overlap", "Cues overlap on the exported raw audio clock.")
    source, asset, rate = next(iter(clocks))
    return {
        "cues": cues,
        "clock": {"source": source, "audio_asset_id": asset, "sample_rate": rate},
        "qualification_digest": canonical_digest(evidence),
    }


def render_subtitles(projection, format):
    """Render escaped, chronological nonoverlapping SRT or WebVTT cues."""
    if format not in {"srt", "vtt"}:
        _refuse("subtitle_format_invalid", "Expected SRT or VTT.")

    def timestamp(value):
        hours, remainder = divmod(value, 3600000)
        minutes, remainder = divmod(remainder, 60000)
        seconds, milliseconds = divmod(remainder, 1000)
        separator = "," if format == "srt" else "."
        return f"{hours:02}:{minutes:02}:{seconds:02}{separator}{milliseconds:03}"

    output = ["WEBVTT", ""] if format == "vtt" else []
    for index, cue in enumerate(projection["cues"], 1):
        output.extend(
            [
                str(index),
                f"{timestamp(cue['start_ms'])} --> {timestamp(cue['end_ms'])}",
                html.escape(cue["text"], quote=False),
                "",
            ]
        )
    return ("\n".join(output) + "\n").encode()
