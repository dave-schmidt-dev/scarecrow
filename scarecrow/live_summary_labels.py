"""Speaker-label canonicalization for pass A items and local reject evidence."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path

from scarecrow.live_summary_context import (
    strip_leading_speaker_prefix as _strip_leading_speaker_prefix,
)
from scarecrow.live_summary_sections import _PLACEHOLDER

log = logging.getLogger(__name__)

REJECTS_FILENAME = "live_summary_rejects.jsonl"
MAX_REJECT_RECORDS = 50

_UNSUPPORTED_SPEAKER_LABEL = re.compile(
    r"^\s*(?:speaker\s*(?:\d+)?|unidentified(?:\s+speaker)?|"
    r"unknown(?:\s+speaker)?)\s*:",
    re.IGNORECASE,
)
# "The speaker" restates the marker unless it heads a longer noun phrase
# ("The speaker of the House", "the speaker who chaired"), which is content.
_REDUNDANT_SPEAKER_WORDS = re.compile(
    r"^(?:the|this) speaker(?!\s+(?:of|who|that|whose)\b)(?:\s+|$)", re.IGNORECASE
)
_CANONICAL_POSSESSIVE_SUFFIX = re.compile(r"^['\u2019]s\b")


def _leading_display_label(text: str, speaker_names) -> tuple[str, str] | None:
    """Recognize only a leading label matching an explicit roster display name."""
    for name in dict.fromkeys(str(name) for name in speaker_names.values() if name):
        match = re.match(
            r"^\s*" + re.escape(name) + r"\s*:\s*(?P<body>\S.*)$",
            text,
            re.IGNORECASE,
        )
        if match is not None:
            return name, match.group("body")
    return None


def _speaker_label_ids(label: str, speaker_names: Mapping[str, str]) -> list[str]:
    """Return all exact display-name mappings so collisions fail closed."""
    folded = label.casefold()
    return [
        identity
        for identity, name in speaker_names.items()
        if name and str(name).casefold() == folded
    ]


def _tidy(text: str) -> str:
    """Collapse gaps left by removed markers and drop a dangling label colon."""
    text = re.sub(r"[ \t]{2,}", " ", text).strip()
    return re.sub(r"^:\s*", "", text)


def _strip_unmapped_markers(text: str, speaker_ids: set[str]) -> str:
    """Drop ``[S:id]`` markers for unmapped speakers and keep the summary text."""
    return _tidy(
        _PLACEHOLDER.sub(
            lambda match: match.group(0) if match.group(1) in speaker_ids else "",
            text,
        )
    )


def _strip_repeated_display_name(
    body: str, identity: str, speaker_names: Mapping[str, str]
) -> str | None:
    """Drop a body-leading repeat of this speaker's own display name.

    ``None`` means the body does not open with the same speaker's name as a
    whole word. The remainder keeps its separator: a single space for a plain
    repeat and the possessive suffix itself for ``Avery's``. Because the
    ``[S:id]`` marker stays, a later rename still renders the new name.
    """
    name = str(speaker_names.get(identity) or "").strip()
    if not name:
        return None
    match = re.match(
        re.escape(name) + r"(?P<poss>['\u2019]s\b)?(?=\s|$)",
        body,
        re.IGNORECASE,
    )
    if match is None:
        return None
    rest = body[match.end() :]
    if match.group("poss") is not None:
        return match.group("poss") + rest
    return " " + rest.lstrip()


def _name_later_markers(text: str, speaker_names: Mapping[str, str]) -> str:
    """Keep each leading marker once; spell any later or repeated one as a name."""
    body, _ = _strip_leading_speaker_prefix(text)
    prefix_end = len(text) - len(body)
    kept: set[str] = set()

    def resolve(match: re.Match[str]) -> str:
        identity = match.group(1)
        if match.start() < prefix_end and identity not in kept:
            kept.add(identity)
            return match.group(0)
        return str(speaker_names.get(identity) or "")

    return _tidy(_PLACEHOLDER.sub(resolve, text))


def _canonicalize_pass_a_text(
    text: str, speaker_ids: set[str], speaker_names: Mapping[str, str] | None
) -> str:
    """Degrade one item's speaker labels instead of rejecting the whole batch.

    A marker for a speaker outside the name map cannot be rendered, so it is
    removed. Only leading markers stay structured; a later or repeated one
    becomes the display name. A unique explicit name label becomes its marker,
    while an ambiguous, unmapped or unsupported label is removed and the body
    kept. An item with no text left after cleanup becomes ``""``.
    """
    speaker_names = speaker_names or {}
    if any(identity not in speaker_ids for identity in _PLACEHOLDER.findall(text)):
        text = _strip_unmapped_markers(text, speaker_ids)
    if _PLACEHOLDER.search(text):
        text = _name_later_markers(text, speaker_names)
    body, leading_ids = _strip_leading_speaker_prefix(text)
    if leading_ids:
        prefix = text[: len(text) - len(body)].rstrip(": \t")
        body = _REDUNDANT_SPEAKER_WORDS.sub("", body).strip()
        if not body:
            return ""
        # Keep an already-canonical possessive marker stable across passes.
        if len(leading_ids) == 1 and _CANONICAL_POSSESSIVE_SUFFIX.match(body):
            return f"{prefix}{body}"
        if len(leading_ids) == 1:
            rest = _strip_repeated_display_name(body, leading_ids[0], speaker_names)
            if rest is not None:
                repeated = f"{prefix}{rest}"
                return repeated if repeated.strip() != prefix.strip() else ""
        return f"{prefix}: {body}"

    label = _leading_display_label(text, speaker_names)
    if label is not None:
        identity_matches = _speaker_label_ids(label[0], speaker_names)
        if len(identity_matches) == 1 and identity_matches[0] in speaker_ids:
            identity = identity_matches[0]
            rest = _strip_repeated_display_name(label[1], identity, speaker_names)
            if rest is not None:
                repeated = f"[S:{identity}]{rest}"
                return repeated if repeated.strip() != f"[S:{identity}]" else ""
            return f"[S:{identity}]: {label[1]}"
        return label[1].strip()
    unsupported = _UNSUPPORTED_SPEAKER_LABEL.match(text)
    if unsupported is not None:
        return text[unsupported.end() :].strip()
    return text


def append_reject_record(
    session_dir, category: str, raw: object, max_bytes: int
) -> None:
    """Append one rejected pass A reply to the recording's capped reject file.

    The file keeps only the last ``MAX_REJECT_RECORDS`` lines. Write failures
    are logged without content and never raise into the scheduler.
    """
    if session_dir is None:
        return
    clipped = (
        raw.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
        if isinstance(raw, str)
        else None
    )
    record = {"t": time.time(), "pass": "A", "category": category, "raw": clipped}
    path = Path(session_dir) / REJECTS_FILENAME
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        if len(lines) > MAX_REJECT_RECORDS:
            _rewrite_atomically(path, lines[-MAX_REJECT_RECORDS:])
    except Exception as exc:
        log.warning(
            "Live summary reject record not written: category=%s error=%s",
            category,
            type(exc).__name__,
        )


def _rewrite_atomically(path: Path, lines: list[str]) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".live-summary-rejects-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.writelines(lines)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(name)
