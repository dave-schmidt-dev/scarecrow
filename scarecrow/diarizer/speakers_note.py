"""Parsing and formatting of the /speakers note syntax."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field

from scarecrow.annotations import project_annotations

# ---------------------------------------------------------------------------
# /speakers parsing
# ---------------------------------------------------------------------------


@dataclass
class SpeakersInfo:
    """Parsed result of a /speakers command."""

    mic_speakers: list[str] = field(default_factory=list)
    sys_speakers: list[str] = field(default_factory=list)


_PREFIX_GLUE_RE = re.compile(r"(?i)(?<=\S)(?=(?:mic|sys):)")


def _tokenize_speakers_note(text: str) -> list[str]:
    """Split a /speakers note into channel/name tokens, quote- and glue-aware.

    Tokenization is two-stage:

    1. ``shlex.split`` (with ``comments=False`` so ``#`` is literal) performs
       quote-aware splitting — a double-quoted run keeps its internal spaces
       and the surrounding quotes are stripped.  So ``sys:"Dr. Smith"`` becomes
       the single token ``sys:Dr. Smith``.  An unbalanced/open quote makes
       shlex raise ``ValueError``; we fall back to plain whitespace splitting so
       a stray quote never crashes note submission.
    2. Each resulting token is then re-split where a ``mic:``/``sys:`` prefix
       runs together with prior content (e.g. ``mic:Dave,sys:Mike`` →
       ``mic:Dave,`` + ``sys:Mike``).  This runs AFTER quotes are consumed, so
       it cannot reach inside a quoted name.

    Returns the ordered list of tokens (channel-prefixed or bare).
    """
    try:
        raw_tokens = shlex.split(text, comments=False)
    except ValueError:
        # Unbalanced quote — degrade gracefully to the legacy whitespace split.
        raw_tokens = text.strip().split()

    tokens: list[str] = []
    for tok in raw_tokens:
        # Insert a sentinel before any run-together mic:/sys: prefix, then split.
        glued = _PREFIX_GLUE_RE.sub("\x00", tok)
        tokens.extend(part for part in glued.split("\x00") if part)
    return tokens


def _scan_speakers_note(text: str) -> tuple[list[str], list[str], list[str]]:
    """Split a note into ``(mic, sys, bare)`` name lists.

    A repeated ``mic:`` or ``sys:`` token replaces the earlier one (last wins);
    bare names accumulate, minus the conjunctions "and" and "&".
    """
    mic: list[str] = []
    sys_names: list[str] = []
    bare: list[str] = []
    for token in _tokenize_speakers_note(text):
        lower = token.lower()
        if lower.startswith("mic:"):
            mic = [n.strip() for n in token[4:].split(",") if n.strip()]
        elif lower.startswith("sys:"):
            sys_names = [n.strip() for n in token[4:].split(",") if n.strip()]
        else:
            bare.extend(n.strip() for n in token.split(",") if n.strip())
    return mic, sys_names, [n for n in bare if n.lower() not in ("and", "&")]


def parse_speakers_note(text: str) -> SpeakersInfo:
    """Parse a /speakers note text into structured speaker info.

    Syntax:
        mic:Dave sys:Mike,Justin     → mic=["Dave"], sys=["Mike", "Justin"]
        mic:Dave,sys:Mike            → mic=["Dave"], sys=["Mike"]   (comma OK)
        sys:Mike,Justin              → mic=[], sys=["Mike", "Justin"]
        mic:Dave                     → mic=["Dave"], sys=[]
        Dave,Sarah,Mike              → mic=["Dave", "Sarah", "Mike"], sys=[]
        sys:"Dr. Smith",Jane         → mic=[], sys=["Dr. Smith", "Jane"]
        mic:Dave sys:"Dr. Smith"     → mic=["Dave"], sys=["Dr. Smith"]
        "Dr. Smith",Sarah  (bare)    → mic=["Dr. Smith", "Sarah"], sys=[]

    Double-quote a name to keep spaces inside it (``sys:"Dr. Smith"``).
    Commas remain the name separator, so a name cannot itself contain a
    comma; everything else (spaces) is preserved when quoted.  An unbalanced
    quote degrades gracefully to the unquoted whitespace-split behaviour.
    """
    mic, sys_names, bare = _scan_speakers_note(text)
    # Bare names — treat as mic speakers (in-person fallback)
    return SpeakersInfo(mic_speakers=mic or bare, sys_speakers=sys_names)


def speakers_note_homes(text: str) -> list[tuple[str, str]]:
    """Return ``(name, home)`` pairs of a /speakers note, in mic, sys, bare order.

    Unlike :func:`parse_speakers_note`, bare names keep their own ``"any"``
    home (they are not folded into the mic list) and are kept even when a
    ``mic:`` token is present. Names under ``mic:`` have home ``"mic"``, names
    under ``sys:`` home ``"sys"``. Duplicates are not removed here.
    """
    mic, sys_names, bare = _scan_speakers_note(text)
    return [
        *((name, "mic") for name in mic),
        *((name, "sys") for name in sys_names),
        *((name, "any") for name in bare),
    ]


def find_last_speakers_note_text(events: list[dict]) -> str | None:
    """Find the raw text of the last SPEAKERS note in a list of events.

    Returns None if no /speakers command was used in the session.
    """
    last_text: str | None = None
    for event in project_annotations(events):
        if event.get("type") == "note" and event.get("tag") == "SPEAKERS":
            last_text = event.get("text", "")
    return last_text


def find_speakers_note(events: list[dict]) -> SpeakersInfo | None:
    """Find the last SPEAKERS note in a list of events.

    Returns None if no /speakers command was used in the session.
    """
    last_text = find_last_speakers_note_text(events)
    if last_text is None:
        return None
    return parse_speakers_note(last_text)


def format_speakers_confirmation(info: SpeakersInfo) -> str:
    """Format a human-readable confirmation string for the /speakers command."""
    parts: list[str] = []
    if info.mic_speakers:
        parts.append(f"mic: {', '.join(info.mic_speakers)}")
    if info.sys_speakers:
        parts.append(f"sys: {', '.join(info.sys_speakers)}")
    if not parts:
        return "No speakers set"
    return f"Speakers set — {' | '.join(parts)}"
