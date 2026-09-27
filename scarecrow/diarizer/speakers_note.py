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
    info = SpeakersInfo()
    tokens = _tokenize_speakers_note(text)
    bare_names: list[str] = []

    for token in tokens:
        lower = token.lower()
        if lower.startswith("mic:"):
            names = token[4:]
            info.mic_speakers = [n.strip() for n in names.split(",") if n.strip()]
        elif lower.startswith("sys:"):
            names = token[4:]
            info.sys_speakers = [n.strip() for n in names.split(",") if n.strip()]
        else:
            # Bare names — treat as mic speakers (in-person fallback)
            bare_names.extend(n.strip() for n in token.split(",") if n.strip())

    # Strip conjunctions that aren't real speaker names
    bare_names = [n for n in bare_names if n.lower() not in ("and", "&")]

    if bare_names and not info.mic_speakers:
        info.mic_speakers = bare_names

    return info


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
