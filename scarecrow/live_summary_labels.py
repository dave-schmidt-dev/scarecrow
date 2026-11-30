"""Speaker-label canonicalization for pass A items and local reject evidence."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from scarecrow import session_layout as layout
from scarecrow.atomic_io import atomic_write_text
from scarecrow.live_summary_context import (
    strip_leading_speaker_prefix as _strip_leading_speaker_prefix,
)
from scarecrow.live_summary_sections import (
    _PLACEHOLDER,
    _ends_with_word,
    _replace_placeholders,
)

log = logging.getLogger(__name__)

# Name alias kept for test imports; source code routes the path through
# session_layout so a state-directory move needs no change here.
REJECTS_FILENAME = layout.LIVE_SUMMARY_REJECTS.name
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
# Quoted passages keep their authors. Apostrophes inside words are not quotes.
_QUOTED_BODY = re.compile(
    r"[\"\u201c\u201d\u00ab\u00bb`]|(?:^|\s)(?:['\u2018](?=\S)|>)"
)


def _leading_display_label(
    text: str, speaker_names, *, plain_sentence: bool = False
) -> tuple[str, str] | None:
    """Recognize only a leading label matching an explicit roster display name."""
    for name in dict.fromkeys(str(name) for name in speaker_names.values() if name):
        match = re.match(
            r"^\s*" + re.escape(name) + r"\s*:\s*(?P<body>\S.*)$",
            text,
            re.IGNORECASE,
        )
        if match is not None:
            return name, match.group("body")
        if plain_sentence:
            # Match the existing whitespace-marker sentence rule for display.
            # Lowercase predicates and possessive/compound subjects keep names.
            match = re.match(
                r"^\s*" + re.escape(name) + r"\s+(?P<body>[A-Z].*)$",
                text,
            )
            if match is not None and not re.match(r"I\b", match.group("body")):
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


def _normalize_leading_speaker_markers(
    text: str,
) -> tuple[str, list[str], str, str] | None:
    """Collapse repeated leading IDs while preserving the marker/body separator."""
    candidate = text.lstrip()
    cursor = 0
    identities: list[str] = []
    seen: set[str] = set()

    while True:
        marker = _PLACEHOLDER.match(candidate, cursor)
        if marker is None:
            return None
        identity = marker.group(1)
        if identity not in seen:
            identities.append(identity)
            seen.add(identity)
        cursor = marker.end()

        whitespace_start = cursor
        while cursor < len(candidate) and candidate[cursor].isspace():
            cursor += 1
        if cursor < len(candidate) and candidate[cursor] == ",":
            cursor += 1
            while cursor < len(candidate) and candidate[cursor].isspace():
                cursor += 1
            if _PLACEHOLDER.match(candidate, cursor) is None:
                return None
            continue
        if _PLACEHOLDER.match(candidate, cursor) is not None:
            continue

        if cursor < len(candidate) and candidate[cursor] == ":":
            cursor += 1
            while cursor < len(candidate) and candidate[cursor].isspace():
                cursor += 1
            separator = ": "
        elif cursor > whitespace_start:
            separator = " "
        else:
            separator = ""
        body = candidate[cursor:]
        prefix = ", ".join(f"[S:{speaker_id}]" for speaker_id in identities)
        normalized = f"{prefix}{separator}{body}"
        return normalized, identities, separator, body


def _display_attributed_text(
    text: str,
    names: Mapping[str, str],
    canonical: Callable[[str], str],
    *,
    include_attribution: bool,
    content_first: bool = False,
) -> tuple[str, dict[str, object] | None]:
    """Render IDs, optionally hiding separable labels without rewriting bodies."""
    if content_first:
        include_attribution = False
    parsed = _normalize_leading_speaker_markers(text)
    if parsed is None:
        if content_first:
            leading = _leading_display_label(text, names, plain_sentence=True)
            if leading is not None:
                label, body = leading
                identities = _speaker_label_ids(label, names)
                if (
                    len({str(canonical(identity)) for identity in identities}) == 1
                    and label.casefold() not in {"unknown", "unidentified"}
                    and not _QUOTED_BODY.search(body)
                ):
                    return _replace_placeholders(body, names, canonical), None
        return _replace_placeholders(text, names, canonical), None

    normalized, raw_ids, separator, body = parsed
    raw_by_identity: dict[str, str] = {}
    for raw_id in raw_ids:
        raw_by_identity.setdefault(str(canonical(raw_id)), raw_id)
    identities = list(raw_by_identity)
    labels = [
        str(names.get(identity) or names.get(raw_id) or "").strip()
        for identity, raw_id in raw_by_identity.items()
    ]
    if (
        not identities
        or len(labels) != len(identities)
        or any(
            not label or label.casefold() in {"unknown", "unidentified"}
            for label in labels
        )
    ):
        return _replace_placeholders(normalized, names, canonical), None

    # Only an explicit colon separates a decorative label from content.
    # Preserve the original body, including named and possessive subjects.
    if (
        content_first
        and separator == ": "
        and body.strip()
        and not _QUOTED_BODY.search(body)
    ):
        return _replace_placeholders(body, names, canonical), None
    # A body that opens its own sentence already has a subject; the leading
    # name only decorates it ("[S:a] Students asked..."). A lowercase body
    # needs the name as its subject ("[S:a] asked...") and keeps it.
    if (
        content_first
        and separator == " "
        and body[:1].isupper()
        and not re.match(r"I\b", body)
        and not _QUOTED_BODY.search(body)
    ):
        return _replace_placeholders(body, names, canonical), None

    label = ", ".join(labels)
    if len(identities) == 1:
        if not separator and re.match(r"['\u2019]s\b", body, re.IGNORECASE):
            return f"{label}{body}", None
        repeated = re.match(
            r"^" + re.escape(label) + r"(?=\s|$|['\u2019]s\b|[,/&])(?P<tail>.*)$",
            body,
            re.DOTALL,
        )
        if repeated is not None:
            remainder = repeated.group("tail").lstrip()
            if not remainder:
                return body.strip(), None
            if re.match(
                r"['\u2019]s\b|(?:and|or|nor|with|of|together|plus)\b|[,/&]",
                remainder,
                re.IGNORECASE,
            ):
                # Keep a possessive or compound subject intact; removing its
                # leading name would leave a fragment or change who acted.
                return body.strip(), None
            body = remainder
            if separator == ": ":
                separator = " "

    if not body.strip():
        return _replace_placeholders(normalized, names, canonical), None
    rendered = f"{label}{separator}{body}"
    if not include_attribution:
        return rendered, None
    attribution = {"speaker_ids": identities, "label": label, "body": body}
    return rendered, attribution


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
        name = str(speaker_names.get(identity) or "").strip()
        before = text[: match.start()]
        stem = before.rstrip()
        if name and stem != before and _ends_with_word(stem, name):
            return ""  # "Dave [S:dave]" names the speaker once
        return name

    return _tidy(_PLACEHOLDER.sub(resolve, text))


def _leading_bare_name_marker(
    text: str, speaker_ids: set[str], speaker_names: Mapping[str, str]
) -> str:
    """Turn a leading bare roster name into that speaker's marker.

    Covers only the shapes that would otherwise store or render the name
    twice: ``Dave [S:dave] ...`` and ``Dave Dave ...``. A single bare name
    stays text (it may start a full name such as "Dave Johnson"). Names match
    case-sensitively and must map to one selected speaker, so ordinary words
    such as "will" or "mark" stay text.
    """
    if _PLACEHOLDER.match(text.lstrip()):
        return text
    for identity in sorted(speaker_ids):
        name = str(speaker_names.get(identity) or "").strip()
        if not name or _speaker_label_ids(name, speaker_names) != [identity]:
            continue
        escaped = re.escape(name)
        repeat = re.match(
            r"^\s*" + escaped + r"\s*(?:\[S:" + re.escape(identity) + r"\]|"
            r"\s" + escaped + r"(?=[\s:]|$))\s*:?\s*(?P<body>.*)$",
            text,
            re.DOTALL,
        )
        if repeat is not None:
            return f"[S:{identity}] {repeat.group('body')}"
    return text


def _canonicalize_pass_a_text(
    text: str,
    speaker_ids: set[str],
    speaker_names: Mapping[str, str] | None,
    decorative_names: Mapping[str, str] | None = None,
) -> str:
    """Degrade one item's speaker labels instead of rejecting the whole batch.

    A marker for a speaker outside the name map cannot be rendered, so it is
    removed. Only leading markers stay structured; a later or repeated one
    becomes the display name. A unique explicit name label becomes its marker,
    while an ambiguous, unmapped or unsupported label is removed and the body
    kept. An item with no text left after cleanup becomes ``""``.

    ``decorative_names`` covers an unattributed request (one named speaker):
    the model is given no names, yet can still copy one onto an item
    ("DrBoateng Week 8 begins"). A leading known name before a capitalized
    sentence or a colon is then removed and the body kept.
    """
    speaker_names = speaker_names or {}
    if any(identity not in speaker_ids for identity in _PLACEHOLDER.findall(text)):
        text = _strip_unmapped_markers(text, speaker_ids)
    if speaker_names:
        text = _leading_bare_name_marker(text, speaker_ids, speaker_names)
    normalized_markers = _normalize_leading_speaker_markers(text)
    if normalized_markers is not None:
        text = normalized_markers[0]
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
    if not speaker_names and decorative_names:
        decorative = _leading_display_label(text, decorative_names, plain_sentence=True)
        if decorative is not None and not _QUOTED_BODY.search(decorative[1]):
            return decorative[1].strip()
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
    path = layout.LIVE_SUMMARY_REJECTS.at(session_dir)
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
    atomic_write_text(path, "".join(lines), mode=0o600)
