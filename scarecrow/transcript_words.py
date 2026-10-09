"""Fold speech-daemon vocabulary pieces into whole-word time spans.

Parakeet reports sub-word vocabulary pieces (``" obser"``, ``"v"``, ``"ation"``)
instead of whole words. This module rebuilds word-level spans for speaker
splitting while treating the transcript text as the sole authority: if the
folded words do not reconstruct the line exactly, no words are returned.
"""

from __future__ import annotations

import logging
import string
import unicodedata
from collections.abc import Mapping
from typing import NamedTuple

log = logging.getLogger(__name__)

_PUNCTUATION = frozenset(string.punctuation)


class WordSpan(NamedTuple):
    """One word's time span: start seconds, end seconds, text."""

    start: float
    end: float
    text: str


def _is_punctuation(char: str) -> bool:
    if char in _PUNCTUATION:
        return True
    return unicodedata.category(char).startswith("P")


def _punctuation_only(text: str) -> bool:
    return all(_is_punctuation(char) for char in text)


def normalize_words(value: object) -> tuple[WordSpan, ...] | None:
    """Coerce stored word records to :class:`WordSpan` tuples, or ``None``."""
    try:
        spans = tuple(_word_span(span) for span in value)
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    return spans or None


def _word_span(span: object) -> WordSpan:
    if isinstance(span, Mapping):
        return WordSpan(float(span["start"]), float(span["end"]), str(span["text"]))
    return WordSpan(float(span[0]), float(span[1]), str(span[2]))


def aggregate_words(text: str, tokens: object) -> list[list[float | str]] | None:
    """Fold vocabulary pieces into ``[[start_s, end_s, text], ...]``.

    A piece starts a new word when it is the first piece or its text starts
    with a space; a punctuation-only piece attaches to the previous word; any
    other piece extends the current word. Times are rounded to three decimals
    and starts are non-decreasing. ``None`` is returned when the pieces do not
    reconstruct *text* after whitespace collapsing.
    """
    if not tokens or not isinstance(text, str):
        return None
    words: list[list[float | str]] = []
    for token in tokens:
        try:
            piece = str(token["text"])
            start = round(float(token["start"]), 3)
            end = round(float(token["end"]), 3)
        except (TypeError, KeyError, ValueError):
            log.debug("Malformed STT token omitted: %r", token)
            return None
        if end < start:
            end = start
        if words and start < float(words[-1][0]):
            log.debug("Non-monotonic STT token start omitted: %r", token)
            return None
        stripped = piece.strip()
        if stripped and _punctuation_only(stripped) and words:
            words[-1][2] = f"{words[-1][2]}{stripped}"
            words[-1][1] = max(float(words[-1][1]), end)
            continue
        if not stripped:
            if words:
                words[-1][1] = max(float(words[-1][1]), end)
            continue
        if not words or piece.startswith(" "):
            words.append([start, end, stripped])
        else:
            words[-1][2] = f"{words[-1][2]}{stripped}"
            words[-1][1] = max(float(words[-1][1]), end)
    if not words:
        return None
    if " ".join(str(word[2]) for word in words) != " ".join(text.split()):
        log.debug("STT word pieces do not reconstruct the transcript line")
        return None
    return words


def split_transcription(
    result: object,
) -> tuple[str | None, tuple[WordSpan, ...] | None]:
    """Split a transcriber result into text and word spans.

    Accepts every shape a duck-typed or test transcriber may return: ``None``,
    a plain string, a ``(text, words)`` pair, or an object carrying ``text``
    and ``words`` attributes.
    """
    if result is None:
        return None, None
    if isinstance(result, str):
        return str(result) or None, normalize_words(getattr(result, "words", None))
    if isinstance(result, (tuple, list)):
        if not result:
            return None, None
        text = result[0]
        words = result[1] if len(result) > 1 else None
        return (str(text) if text else None), normalize_words(words)
    text = getattr(result, "text", None)
    words = getattr(result, "words", None)
    return (str(text) if text else None), normalize_words(words)
