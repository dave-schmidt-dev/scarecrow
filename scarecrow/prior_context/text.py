"""Deterministic text helpers shared by signatures, scoring and the prompt block."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable

_WORD = re.compile(r"[a-z0-9][a-z0-9'-]*[a-z0-9]|[a-z0-9]")
_SPACE = re.compile(r"\s+")
_SENTENCE = re.compile(r"(?<=[.!?])\s+")

_STOPWORD_TEXT = """
    a about above after again against all also am an and any are around as at
    back be because been before being below between both but by can could
    did do does doing done down during each else even ever every few for from
    further get gets getting go going gone got had has have having he her here
    hers him his how i if in into is it its just know let like make many may
    me might more most much must my need no nor not now of off ok okay on once
    one only or other our ours out over own really right said same say says
    see she should so some still such sure take than thank thanks that the
    their them then there these they thing things think this those though
    through to too two under until up us very want was way we well were what
    when where which while who whom why will with would yeah yes yet you your
    yours um uh oh hmm meeting call session recording today tomorrow yesterday
    week going gonna wanna kind sort lot bit time
"""
#: Words too common to say two recordings share a topic.
STOPWORDS = frozenset(_STOPWORD_TEXT.split())


def normalize_name(value: str) -> str:
    """Casefold and collapse a person name so spellings compare equal."""
    text = unicodedata.normalize("NFKC", value or "").casefold()
    return _SPACE.sub(" ", re.sub(r"[^\w\s'-]", " ", text)).strip()


def tokens(text: str) -> list[str]:
    """Lower-case content words of *text* (stopwords and short words removed)."""
    folded = unicodedata.normalize("NFKC", text or "").casefold()
    return [
        word
        for word in _WORD.findall(folded)
        if len(word) >= 3 and word not in STOPWORDS and not word.isdigit()
    ]


def top_keywords(texts: Iterable[str], limit: int) -> list[str]:
    """Most frequent content words, ties broken alphabetically (deterministic)."""
    counts = Counter(word for text in texts for word in tokens(text))
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [word for word, _ in ranked[:limit]]


def sanitize(value: str) -> str:
    """Return *value* on one line with control and format characters removed.

    Values from earlier recordings are untrusted model input: no newline may
    break out of the fenced block, and fence-like runs are collapsed.
    """
    cleaned = "".join(
        " " if unicodedata.category(ch).startswith(("C", "Z")) else ch
        for ch in unicodedata.normalize("NFKC", value or "")
    )
    cleaned = re.sub(r"={3,}|-{3,}|`{3,}|<{2,}|>{2,}", " ", cleaned)
    return _SPACE.sub(" ", cleaned).strip()


def sentences(text: str, max_chars: int) -> list[str]:
    """Split prose into sanitized sentences, skipping any over *max_chars*.

    A sentence that is too long is skipped whole, never cut, so nothing
    reaches a prompt truncated mid-thought.
    """
    result = []
    for paragraph in (text or "").split("\n"):
        line = paragraph.strip()
        if not line or line.startswith(("#", "- [", "---", "*Generated")):
            continue
        line = re.sub(r"^[-*]\s+", "", line)
        for sentence in _SENTENCE.split(line):
            clean = sanitize(sentence)
            if clean and len(clean) <= max_chars:
                result.append(clean)
    return result
