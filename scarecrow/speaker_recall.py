"""Recall speaker hints from prior same-class sessions.

When the user types a bare ``/sp`` with no arguments in a recurring class
session (e.g. ITN260), this module looks up the most recent prior session
sharing the same class tag, reconstructs a speaker-hint string, and returns
it so the app can prefill the note input.

**Tag matching:** session directories are named
``YYYY-MM-DD_HH-MM-SS[_slug]``.  The slug is set via ``/mn``/``/meeting``.
The *class tag* is the text of the slug before its first ``-``.  For
example slug ``itn260-week3`` → tag ``itn260``.  Only sessions whose slug's
leading segment exactly matches the current tag are considered, and the
current session itself is excluded.

**Source preference (newest wins):**
1. ``speakers.json`` (cluster→name map from the post-session review pass)
   via :func:`scarecrow.diarizer.load_speaker_overrides`.  Names from this
   file have no channel information, so they are all defaulted to the
   ``sys:`` channel (these are the remote participants / instructor).
2. Raw ``SPEAKERS`` note text in ``transcript.jsonl`` via
   :func:`scarecrow.diarizer.find_speakers_note`.  The channel structure
   from the original ``/sp mic:X sys:Y`` note is preserved verbatim.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from scarecrow.diarizer import (
    find_last_speakers_note_text,
    load_speaker_overrides,
    read_events,
)

log = logging.getLogger(__name__)

# Session directory names are always at least 19 characters: YYYY-MM-DD_HH-MM-SS
_TIMESTAMP_LEN = 19
_SLUG_SEP = "_"

#: Wall-clock budget for one recall scan, in seconds.
#:
#: The native bridge dispatches commands inline on its socket reader thread,
#: so a scan that runs long stops heartbeats being answered and the Mac
#: client tears the bridge down as unresponsive.  Well under the client's
#: 10 s heartbeat interval, so a slow library costs a failed recall rather
#: than a dropped connection.
RECALL_SCAN_DEADLINE = 3.0


class RecallScanTimeoutError(Exception):
    """Raised when a recall scan hits :data:`RECALL_SCAN_DEADLINE`.

    Distinct from returning ``None``: "we looked everywhere and found no
    prior speakers" and "we ran out of time" are different answers, and only
    the second one is worth retrying.
    """

    def __init__(self, scanned: int, candidates: int) -> None:
        super().__init__(
            f"speaker recall scan exceeded {RECALL_SCAN_DEADLINE:.1f}s "
            f"after {scanned} of {candidates} candidate(s)"
        )
        self.scanned = scanned
        self.candidates = candidates


def _extract_tag(session_dir: Path) -> str | None:
    """Extract the class tag (leading slug segment) from a session directory name.

    Args:
        session_dir: Path to the session directory.

    Returns:
        The leading slug segment (lower-case), or ``None`` if the directory
        name has no slug (i.e. no underscore after the timestamp prefix).

    Examples:
        ``2026-01-15_10-00-00_itn260-week3`` → ``"itn260"``
        ``2026-01-15_10-00-00_itn260``       → ``"itn260"``
        ``2026-01-15_10-00-00``              → ``None``
    """
    name = session_dir.name
    if len(name) <= _TIMESTAMP_LEN:
        return None
    # Character after timestamp must be the separator underscore
    if name[_TIMESTAMP_LEN] != _SLUG_SEP:
        return None
    slug = name[_TIMESTAMP_LEN + 1 :]
    if not slug:
        return None
    # Leading segment is everything before the first hyphen
    leading = slug.split("-")[0]
    return leading.lower() if leading else None


def _quote_name(name: str) -> str:
    """Double-quote a speaker name if it contains a space, comma, or quote.

    The ``/sp`` parser (:func:`scarecrow.diarizer.parse_speakers_note`) is
    quote-aware: a double-quoted name keeps its internal spaces.  Names with
    no special characters are returned unchanged so unquoted hints stay tidy.
    A literal double-quote inside the name is escaped by doubling it, matching
    what ``shlex`` accepts when re-parsing.

    Args:
        name: The raw speaker name.

    Returns:
        The name, double-quoted only if it needs quoting.
    """
    if any(ch in name for ch in (" ", ",", '"')):
        escaped = name.replace('"', '""')
        return f'"{escaped}"'
    return name


def _hint_from_overrides(overrides: dict[str, str]) -> str | None:
    """Build a ``/sp sys:…`` hint string from ``speakers.json`` cluster→name mappings.

    All names are assigned to the ``sys:`` channel because ``speakers.json``
    carries no channel information — the remote participants are always sys.
    Names containing spaces (or other special characters) are double-quoted
    so the hint round-trips through the parser (e.g. ``sys:"Dr. Smith",Jane``).

    Args:
        overrides: Mapping of cluster label → speaker name.

    Returns:
        A hint string like ``'/sp sys:"Dr. Smith",Jane'``, or ``None`` if
        *overrides* is empty after filtering blank values.
    """
    names = [v.strip() for v in overrides.values() if v.strip()]
    if not names:
        return None
    return "/sp sys:" + ",".join(_quote_name(n) for n in names)


def _hint_from_speakers_note(text: str) -> str | None:
    """Reconstruct a ``/sp …`` hint string from the raw SPEAKERS note text.

    The raw note text is used verbatim (stripped), preserving the original
    channel structure (``mic:X sys:Y``).  Returns ``None`` if *text* is
    blank after stripping.

    Args:
        text: The raw text payload from a SPEAKERS note event.

    Returns:
        A hint string like ``"/sp mic:Dave sys:Dr. Smith"``, or ``None`` if
        the text is empty.
    """
    stripped = text.strip()
    if not stripped:
        return None
    return f"/sp {stripped}"


def recall_speaker_hint(
    base_dir: Path, current_session_dir: Path
) -> tuple[str, str] | None:
    """Look up a speaker-hint string from the most recent matching prior session.

    Scans *base_dir* for sibling session directories whose slug's leading
    hyphen-segment matches the current session's tag and that started
    strictly before *current_session_dir*.  The most recent prior matching
    session that yields usable speaker names wins.

    Within the winning session:
    * ``speakers.json`` is preferred (post-review cluster→name map).
    * Falls back to the raw SPEAKERS note in ``transcript.jsonl``.

    Args:
        base_dir: Parent directory containing all session directories
            (e.g. ``~/recordings``).
        current_session_dir: The live session directory to exclude from
            the search.

    Returns:
        A ``(hint_string, prior_slug)`` tuple where *hint_string* is ready
        to drop into the note ``Input`` widget (e.g. ``"/sp sys:Dr. Smith"``)
        and *prior_slug* is the name of the matched prior session directory
        (for the overlay confirmation line).  Returns ``None`` when no
        matching prior session with usable speaker names is found, or when
        the current session has no class tag (i.e. no slug, or a slug with
        no hyphen structure).
    """
    tag = _extract_tag(current_session_dir)
    if not tag:
        log.debug(
            "recall_speaker_hint: current session %s has no class tag — skipping",
            current_session_dir.name,
        )
        return None

    log.debug(
        "recall_speaker_hint: scanning %s for tag %r (excluding %s)",
        base_dir,
        tag,
        current_session_dir.name,
    )

    # Collect candidate session dirs: have a slug whose leading segment == tag,
    # started strictly before the current session, and are actual directories.
    current_ts = current_session_dir.name[:_TIMESTAMP_LEN]
    candidates: list[Path] = []
    try:
        for entry in base_dir.iterdir():
            if not entry.is_dir():
                continue
            if entry == current_session_dir:
                continue
            # Must start with timestamp prefix
            if len(entry.name) < _TIMESTAMP_LEN:
                continue
            # Only recall from sessions that started before this one — "most
            # recent prior", not merely "newest matching". This excludes
            # same- or future-timestamped siblings (lexicographic compare is
            # chronological for YYYY-MM-DD_HH-MM-SS).
            if entry.name[:_TIMESTAMP_LEN] >= current_ts:
                continue
            entry_tag = _extract_tag(entry)
            if entry_tag == tag:
                candidates.append(entry)
    except OSError:
        log.exception("recall_speaker_hint: failed to scan base_dir %s", base_dir)
        return None

    if not candidates:
        log.debug("recall_speaker_hint: no prior sessions with tag %r", tag)
        return None

    # Sort newest-first by the timestamp prefix (lexicographic == chronological
    # for YYYY-MM-DD_HH-MM-SS).
    candidates.sort(key=lambda p: p.name[:_TIMESTAMP_LEN], reverse=True)
    log.debug(
        "recall_speaker_hint: %d candidate(s) for tag %r: %s",
        len(candidates),
        tag,
        [c.name for c in candidates[:5]],
    )

    deadline = time.monotonic() + RECALL_SCAN_DEADLINE
    for scanned, candidate in enumerate(candidates):
        if time.monotonic() >= deadline:
            log.warning(
                "recall_speaker_hint: gave up after %d of %d candidate(s) in %s",
                scanned,
                len(candidates),
                base_dir,
            )
            raise RecallScanTimeoutError(scanned, len(candidates))
        hint = _hint_for_session(candidate)
        if hint is not None:
            log.debug("recall_speaker_hint: matched %s → %r", candidate.name, hint)
            return hint, candidate.name

    log.debug("recall_speaker_hint: no usable speaker names found in any candidate")
    return None


def _hint_for_session(session_dir: Path) -> str | None:
    """Extract a hint string from a single prior session directory.

    Checks ``speakers.json`` first, then falls back to the raw SPEAKERS note
    in ``transcript.jsonl``.

    Args:
        session_dir: A prior session directory to inspect.

    Returns:
        A ``/sp …`` hint string, or ``None`` if no usable names are found.
    """
    # 1. Prefer speakers.json (post-review mappings)
    try:
        overrides = load_speaker_overrides(session_dir)
        if overrides:
            hint = _hint_from_overrides(overrides)
            if hint:
                log.debug(
                    "_hint_for_session: %s → speakers.json → %r",
                    session_dir.name,
                    hint,
                )
                return hint
    except Exception:
        log.debug(
            "_hint_for_session: speakers.json unreadable for %s, trying transcript",
            session_dir.name,
        )

    # 2. Fall back to raw SPEAKERS note in transcript.jsonl.
    # Use the raw note text verbatim so that multi-word names and the original
    # channel structure (mic:/sys:) are preserved exactly as the user typed them.
    transcript = session_dir / "transcript.jsonl"
    if not transcript.exists():
        return None
    try:
        events = read_events(transcript)
        raw_text = find_last_speakers_note_text(events)
        if raw_text is None:
            return None
        return _hint_from_speakers_note(raw_text)
    except Exception:
        log.debug(
            "_hint_for_session: failed to read transcript for %s",
            session_dir.name,
        )
