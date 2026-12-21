"""Conservative, deterministic duplicate suppression for live summary points."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence

_PLACEHOLDER = re.compile(r"\[S:([^\]]+)\]")
_LIST_KEYS = ("key_points", "decisions", "action_items", "open_questions")
_TOKEN = re.compile(
    r"[+-]?\$?\d+(?:[.,]\d+)*(?:[kKmMbB%])?"
    r"|[A-Za-z0-9]+(?:'[A-Za-z0-9]+)?"
    r"|[^A-Za-z0-9\s]",
    re.ASCII,
)
_ARTICLES = frozenset({"a", "an", "the"})
_CASE_AMBIGUOUS_INITIAL = frozenset(
    {"may", "will", "can", "could", "would", "should", "shall", "must", "might", "us"}
)
_RIGHT_SINGLE_QUOTE = "\u2019"
_QUOTE_CLOSE = {
    '"': '"',
    "'": "'",
    "\u201c": "\u201d",
    "\u2018": _RIGHT_SINGLE_QUOTE,
    "\u00ab": "\u00bb",
    "\u2039": "\u203a",
}
_QUOTE_OPEN = frozenset(_QUOTE_CLOSE)
_QUOTE_ENDS = frozenset(_QUOTE_CLOSE.values())


def _item_text(item: object) -> str:
    """Extract text from a stamped mapping or legacy string."""
    if isinstance(item, Mapping):
        return str(item.get("text", ""))
    return item if isinstance(item, str) else ""


def _extract_speaker_markers(text: str) -> tuple[str, ...]:
    return tuple(_PLACEHOLDER.findall(text))


def _strip_speaker_markers(text: str) -> str:
    """Strip only leading speaker placeholders, leaving all point text intact."""
    return re.sub(r"^(?:\[S:[^\]]+\](?:,\s*)?)+[:\s]*", "", text).strip()


def _quoted_parts(text: str) -> list[tuple[bool, str]] | None:
    """Split literal quoted spans from prose; unmatched quote marks abstain."""
    parts: list[tuple[bool, str]] = []
    quote: str | None = None
    outside_start = 0
    quote_start = 0
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            index += 2
            continue
        previous = text[index - 1] if index else ""
        following = text[index + 1] if index + 1 < len(text) else ""
        if quote is None:
            if char in {"'", _RIGHT_SINGLE_QUOTE}:
                if previous.isalnum() and following.isalnum():
                    # Apostrophes inside contractions are not delimiters.
                    index += 1
                    continue
                if previous.isalnum() or char == _RIGHT_SINGLE_QUOTE:
                    return None
            if char in _QUOTE_OPEN:
                parts.append((False, text[outside_start:index]))
                quote = _QUOTE_CLOSE[char]
                quote_start = index
                index += 1
                continue
            if char in _QUOTE_ENDS:
                return None
        elif char == quote:
            if char == "'" and previous.isalnum() and following.isalnum():
                index += 1
                continue
            parts.append((True, text[quote_start : index + 1]))
            quote = None
            outside_start = index + 1
        index += 1
    if quote is not None:
        return None
    parts.append((False, text[outside_start:]))
    return parts


def _fold_sentence_initial(token: str) -> str:
    """Ignore sentence case but retain uppercase acronyms and one-letter IDs."""
    if (
        token.isascii()
        and token.isalpha()
        and token.lower() not in _CASE_AMBIGUOUS_INITIAL
        and not token.isupper()
    ):
        return token.lower()
    return token


def _is_case_sensitive_name(token: str) -> bool:
    """Treat uppercase letters in the next token as a possible name or ID."""
    return any(char.isupper() for char in token if char.isalpha())


def _quoted_first_word(text: str) -> str:
    """Read the first ASCII word from an already quoted span."""
    content = text[1:-1]
    return next(
        (
            token
            for token in _TOKEN.findall(content)
            if any(char.isalnum() for char in token)
        ),
        "",
    )


def _following_word(tokens: list[tuple[str, str]], start: int) -> str:
    for kind, token in tokens[start:]:
        candidate = _quoted_first_word(token) if kind == "quoted" else token
        if any(char.isalnum() for char in candidate):
            return candidate
    return ""


def _may_omit_article(tokens: list[tuple[str, str]], index: int) -> bool:
    """Omit an article only when capitalization does not suggest an identifier."""
    kind, token = tokens[index]
    if kind != "plain" or token.lower() not in _ARTICLES:
        return False
    if token == "A":
        return False
    following = _following_word(tokens, index + 1)
    if _is_case_sensitive_name(following):
        return False
    if token.islower():
        return True
    at_sentence_start = index == 0
    if index:
        prior_kind, prior = tokens[index - 1]
        at_sentence_start = at_sentence_start or (
            prior_kind == "plain" and prior in {".", "!", "?"}
        )
        at_sentence_start = at_sentence_start or (
            prior_kind == "quoted" and len(prior) > 2 and prior[-2] in {".", "!", "?"}
        )
    return at_sentence_start


def _exact_key(text: str) -> str | None:
    """Normalize outside-quote whitespace while retaining quoted spans literally."""
    parts = _quoted_parts(_strip_speaker_markers(text))
    if parts is None:
        return None
    normalized: list[str] = []
    initial_pending = True
    for quoted, part in parts:
        if quoted:
            normalized.append(part)
            if part:
                initial_pending = False
            continue
        part = re.sub(r"\s+", " ", part)
        if initial_pending and part.strip():
            match = re.match(r"\s*([A-Za-z]+)", part, re.ASCII)
            if match:
                start, end = match.span(1)
                part = (
                    part[:start] + _fold_sentence_initial(match.group(1)) + part[end:]
                )
            initial_pending = False
        normalized.append(part)
    text = "".join(normalized).strip()
    # A final period is presentation. Other punctuation can change intent.
    if parts and not parts[-1][0]:
        text = text.removesuffix(".")
    return text


def _near_tokens(text: str) -> tuple[tuple[str, str], ...] | None:
    """Tokenize prose while keeping each quoted span as one literal token."""
    text = _strip_speaker_markers(text)
    if not text or not text.isascii():
        return None
    parts = _quoted_parts(text)
    if parts is None:
        return None
    # A final period is formatting; question and exclamation marks remain.
    if parts and not parts[-1][0] and parts[-1][1].endswith("."):
        parts[-1] = (False, parts[-1][1][:-1])
    tokens = [
        ("quoted", part) if quoted else ("plain", token)
        for quoted, part in parts
        for token in ([part] if quoted else _TOKEN.findall(part))
    ]
    result: list[tuple[str, str]] = []
    for index, (kind, token) in enumerate(tokens):
        if _may_omit_article(tokens, index):
            continue
        result.append((kind, token))
    if result and result[0][0] == "plain" and result[0][1].isalpha():
        result[0] = ("plain", _fold_sentence_initial(result[0][1]))
    return tuple(result)


def is_exact_duplicate(text_a: str, text_b: str) -> bool:
    """Match outside-quote formatting while preserving literal quoted values."""
    if _extract_speaker_markers(text_a) != _extract_speaker_markers(text_b):
        return False
    key_a = _exact_key(text_a)
    key_b = _exact_key(text_b)
    return key_a is not None and key_b is not None and key_a == key_b


def is_near_duplicate(candidate_text: str, prior_text: str) -> bool:
    """Match only ordered ASCII tokens differing by omitted articles."""
    if _extract_speaker_markers(candidate_text) != _extract_speaker_markers(prior_text):
        return False
    candidate = _near_tokens(candidate_text)
    prior = _near_tokens(prior_text)
    return bool(candidate and prior and candidate == prior)


def is_duplicate_point(
    candidate_text: str,
    prior_items: Sequence[Mapping[str, object] | str],
) -> bool:
    """Check exact matches across a section and near matches in its recent 20."""
    if not _strip_speaker_markers(candidate_text):
        return True
    for prior in prior_items:
        if is_exact_duplicate(candidate_text, _item_text(prior)):
            return True
    for prior in prior_items[-20:]:
        if is_near_duplicate(candidate_text, _item_text(prior)):
            return True
    return False


def repeats_shown_point(
    candidate_text: str,
    shown_items: Sequence[Mapping[str, object] | str],
) -> bool:
    """Whether a note-derived item only repeats a point already shown.

    Pass B can echo the transcript summary it was shown. Beyond
    ``is_duplicate_point``, an echo without speaker markers also repeats an
    attributed row with the same text: dropping the markers adds nothing.
    """
    if is_duplicate_point(candidate_text, shown_items):
        return True
    if _extract_speaker_markers(candidate_text):
        return False
    key = _exact_key(candidate_text)
    return key is not None and any(
        _exact_key(_item_text(item)) == key for item in shown_items
    )


def _item_order_key(item: Mapping[str, object], source_index: int) -> tuple[float, int]:
    """Sort duplicate candidates by finite timestamp, then original order."""
    try:
        timestamp = float(item.get("t", math.inf))
    except (TypeError, ValueError):
        timestamp = math.inf
    if not math.isfinite(timestamp):
        timestamp = math.inf
    return timestamp, source_index


def _duplicate_indexes(
    candidate: str,
    kept: Sequence[Mapping[str, object]],
    eligible: set[int],
) -> set[int]:
    """Find eligible exact points anywhere and near points in the recent window."""
    matches = {
        index
        for index, prior in enumerate(kept)
        if index in eligible and is_exact_duplicate(candidate, _item_text(prior))
    }
    recent_start = max(0, len(kept) - 20)
    matches.update(
        index
        for index in range(recent_start, len(kept))
        if index in eligible and is_near_duplicate(candidate, _item_text(kept[index]))
    )
    return matches


def deduplicate_section_items(
    items: Sequence[Mapping[str, object] | str],
    rewritten_ids: set[str] | None = None,
) -> list[dict[str, object]]:
    """Deduplicate eligible items, retaining the earliest matching row verbatim.

    During a context rebase, a collision is considered when either row was
    rewritten. This catches an earlier rewritten row that collides with a later
    untouched row, while leaving pre-existing untouched duplicates alone.
    """
    kept: list[dict[str, object]] = []
    source_indexes: list[int] = []
    for source_index, item in enumerate(items):
        if isinstance(item, Mapping):
            copy = dict(item)
        elif isinstance(item, str):
            copy = {"text": item, "t": 0.0}
        else:
            continue
        text = str(copy.get("text", ""))
        if not _strip_speaker_markers(text):
            continue
        item_id = str(copy.get("id", ""))
        rewritten = rewritten_ids is None or item_id in rewritten_ids
        eligible_prior = {
            index
            for index, prior in enumerate(kept)
            if rewritten_ids is None
            or rewritten
            or str(prior.get("id", "")) in rewritten_ids
        }
        matches = _duplicate_indexes(text, kept, eligible_prior)
        if not matches:
            kept.append(copy)
            source_indexes.append(source_index)
            continue

        # Resolve duplicates to the row with the earliest finite timestamp.
        earliest_prior = min(
            matches,
            key=lambda index: _item_order_key(kept[index], source_indexes[index]),
        )
        if _item_order_key(copy, source_index) < _item_order_key(
            kept[earliest_prior], source_indexes[earliest_prior]
        ):
            insertion = min(matches)
            kept[insertion] = copy
            source_indexes[insertion] = source_index
            for index in sorted(matches - {insertion}, reverse=True):
                del kept[index]
                del source_indexes[index]
        else:
            for index in sorted(matches - {earliest_prior}, reverse=True):
                del kept[index]
                del source_indexes[index]
    return kept


def item_ids(sections: Mapping, namespace: str = "transcript") -> dict:
    """Add deterministic IDs to legacy rows without changing text or time."""
    result = dict(sections)
    for key in _LIST_KEYS:
        result[key] = []
        for index, item in enumerate(sections.get(key, []) or []):
            if isinstance(item, str):
                copy: dict[str, object] = {"text": item, "t": 0.0}
            elif isinstance(item, Mapping):
                copy = dict(item)
            else:
                continue
            token = json.dumps(
                [namespace, key, index, copy.get("t"), copy.get("text")],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            copy.setdefault("id", hashlib.sha256(token.encode()).hexdigest()[:24])
            result[key].append(copy)
    return result
