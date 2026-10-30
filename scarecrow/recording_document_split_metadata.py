"""Versioned saved speaker-split metadata and source-bound validation."""

from __future__ import annotations

from .mic_speaker_defaults import canonical_speaker_name
from .recording_document import DocumentCorruptError, RecordingDocument

HUMAN_SPEAKER_SPLITS_KEY = "__human_speaker_splits_v1__"


def source_word_boundaries(text: str) -> tuple[list[str], list[int]]:
    """Return shared whitespace tokens and their immutable codepoint ends."""
    if not isinstance(text, str):
        raise ValueError("split source text must be a string")
    tokens = text.split()
    if not tokens:
        raise ValueError("split source text has no words")
    boundaries = [0]
    cursor = 0
    for token in tokens:
        start = text.find(token, cursor)
        if start < cursor or start < 0:
            raise ValueError("source tokenizer could not anchor words")
        cursor = start + len(token)
        boundaries.append(cursor)
    if text[cursor:].strip():
        raise ValueError("source tokenizer left unanchored text")
    return tokens, boundaries


def validate_split_metadata(
    value: object, doc: RecordingDocument | None = None
) -> None:
    """Validate persisted split ranges and, when available, their source anchors."""
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "splits", "mixed_exclusions"}
        or type(value.get("version")) is not int
        or value["version"] != 1
        or not isinstance(value.get("splits"), dict)
        or not isinstance(value.get("mixed_exclusions"), list)
    ):
        raise DocumentCorruptError("invalid human speaker split metadata")
    if len(value["splits"]) > 4096 or len(value["mixed_exclusions"]) > 4096:
        raise DocumentCorruptError("human speaker split capacity exceeded")
    entries = {entry.entry_id: entry for entry in doc.entries} if doc else {}
    for entry_id, split in value["splits"].items():
        if (
            not isinstance(entry_id, str)
            or not entry_id
            or not isinstance(split, dict)
            or set(split)
            != {
                "source_digest",
                "run_id",
                "segment_id",
                "source",
                "cluster_label",
                "parts",
            }
            or not isinstance(split.get("source_digest"), str)
            or not split["source_digest"]
            or not all(
                isinstance(split.get(key), str) and split[key]
                for key in ("segment_id", "source")
            )
            or not isinstance(split.get("cluster_label"), str)
            or (
                split.get("run_id") is not None
                and (
                    not isinstance(split["run_id"], str)
                    or not split["run_id"]
                    or not split["cluster_label"]
                )
            )
            or not isinstance(split.get("parts"), list)
            or len(split["parts"]) not in (1, 2)
        ):
            raise DocumentCorruptError("invalid human speaker split row")
        cursor = 0
        for part in split["parts"]:
            if (
                not isinstance(part, dict)
                or set(part) != {"start", "end", "speaker"}
                or type(part.get("start")) is not int
                or type(part.get("end")) is not int
                or part["start"] != cursor
                or part["end"] <= part["start"]
                or canonical_speaker_name(part.get("speaker")) is None
            ):
                raise DocumentCorruptError("invalid human speaker split range")
            if doc is not None:
                entry = entries.get(entry_id)
                if (
                    entry is None
                    or not entry.original_text[part["start"] : part["end"]].strip()
                ):
                    raise DocumentCorruptError("empty human speaker split range")
            cursor = part["end"]
        if doc is not None:
            entry = entries.get(entry_id)
            if (
                entry is None
                or entry.entry_type != "transcript"
                or entry.source_digest != split["source_digest"]
                or cursor != len(entry.original_text)
            ):
                raise DocumentCorruptError("human speaker split source anchor mismatch")
            try:
                _tokens, boundaries = source_word_boundaries(entry.original_text)
            except ValueError as exc:
                raise DocumentCorruptError(
                    "human speaker split word anchor mismatch"
                ) from exc
            if any(part["end"] not in boundaries for part in split["parts"][:-1]):
                raise DocumentCorruptError(
                    "human speaker split is not at a word boundary"
                )
        if len(split["parts"]) == 2 and (
            canonical_speaker_name(split["parts"][0]["speaker"])
            == canonical_speaker_name(split["parts"][1]["speaker"])
        ):
            raise DocumentCorruptError("two split parts need distinct speaker names")
    for scope in value["mixed_exclusions"]:
        if (
            not isinstance(scope, dict)
            or set(scope)
            != {
                "recording_id",
                "source_sha256",
                "run_id",
                "segment_id",
                "source",
                "cluster_label",
            }
            or not all(isinstance(scope.get(key), str) and scope[key] for key in scope)
            or len(scope["source_sha256"]) != 64
            or any(c not in "0123456789abcdef" for c in scope["source_sha256"])
        ):
            raise DocumentCorruptError("invalid mixed-cluster exclusion")
        if doc is not None and (
            scope["recording_id"] != doc.session_id
            or scope["source_sha256"] != doc.source_sha256
        ):
            raise DocumentCorruptError("foreign mixed-cluster exclusion")
