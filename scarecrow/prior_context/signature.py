"""Derived per-recording signature ``prior_signature.json``.

A signature holds what prior context compares and quotes: the scoring
:class:`~.scoring.Profile` plus bounded decisions, open tasks and summary
passages. It is built from the recording's effective snapshot, so sealed
INPLACE edits (and removed lines, which the projection already drops) flow
through, and speaker names come from the projection, never raw voice
overrides. It is a derived cache next to the recording; raw INV-11 artifacts
and ``transcript.jsonl`` are never written.

The cache is reused while a cheap fingerprint of the files that feed the
snapshot is unchanged; any edit, selection or draft changes it.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.recording_root_summary import legacy_root_summary
from scarecrow.session_layout import (
    PRIOR_SIGNATURE,
    RECORDING_DOCUMENT,
    RECORDING_HUMAN_DRAFT,
    SPEAKER_OPS,
    SUMMARY_VERSIONS,
    LayoutInTransitionError,
    resolve_relative,
)

from .block import MAX_ITEM_CHARS, PriorSource
from .identity import is_recording_key, recording_key
from .scoring import Participant, Profile
from .text import normalize_name, sentences, tokens, top_keywords
from .title import read_events, recording_date, title_from_events

log = logging.getLogger(__name__)

FILENAME = PRIOR_SIGNATURE.name
SCHEMA = 2
MAX_ORGANIZATION_CHARS = 80
ORGANIZATION_ROLES = frozenset({"absent", "internal", "external"})
MAX_BYTES = 64 * 1024
MAX_PARTICIPANTS = 24
MAX_CONTEXT_KEYWORDS = 20
MAX_TRANSCRIPT_KEYWORDS = 40
MAX_DECISIONS = 5
MAX_TASKS = 5
MAX_PASSAGES = 12
#: Files whose change can change the effective snapshot.
FINGERPRINT_FILES = (
    "transcript.jsonl",
    RECORDING_DOCUMENT.name,  # layout-ok: key: fingerprint entry name
    RECORDING_HUMAN_DRAFT.name,  # layout-ok: key: fingerprint entry name
    SPEAKER_OPS.name,  # layout-ok: key: fingerprint entry name
    "summary.md",
    SUMMARY_VERSIONS.name,  # layout-ok: key: fingerprint entry name
)
_PLACEHOLDER = re.compile(
    r"^(?:(?:speaker|spk|person|participant|voice|guest)[\s_-]*[0-9a-z]?\d*|"
    r"unknown|mic|sys|system|me|you|remote|local)$"
)
_KEY_POINT = re.compile(r"^[-*]\s+(?!\[[ xX]\])(.+)$")


@dataclass(frozen=True)
class Signature:
    """The comparable and quotable content of one recording."""

    recording_key: str
    title: str
    date: str
    profile: Profile
    decisions: tuple[str, ...] = ()
    open_tasks: tuple[str, ...] = ()
    passages: tuple[str, ...] = ()
    source_sha256: str = ""
    projection_digest: str = ""
    fingerprint: tuple = field(default_factory=tuple)

    def source(self) -> PriorSource:
        """Return the prompt-block content of this recording."""
        return PriorSource(
            key=self.recording_key,
            title=self.title,
            date=self.date,
            decisions=self.decisions,
            open_tasks=self.open_tasks,
            passages=self.passages,
        )

    def to_dict(self) -> dict:
        """Serialize for the cache file."""
        return {
            "schema": SCHEMA,
            "recording_key": self.recording_key,
            "title": self.title,
            "date": self.date,
            "participants": [
                {
                    "name": p.name,
                    "person_id": p.person_id,
                    "organization": p.organization,
                    "organization_role": p.organization_role,
                }
                for p in self.profile.participants
            ],
            "title_tokens": list(self.profile.title_tokens),
            "context_keywords": list(self.profile.context_keywords),
            "transcript_keywords": list(self.profile.transcript_keywords),
            "decisions": list(self.decisions),
            "open_tasks": list(self.open_tasks),
            "passages": list(self.passages),
            "source_sha256": self.source_sha256,
            "projection_digest": self.projection_digest,
            "fingerprint": [list(item) for item in self.fingerprint],
        }


def fingerprint(session_dir: Path) -> tuple:
    """Return ``(name, size, mtime_ns)`` for each snapshot input file.

    The root ``summary.md`` entry counts only a legacy original: an owned
    copy is republished content whose presence, absence and rewrite must not
    invalidate the cache (the recording document entry already changes with
    every selection).

    Raises:
        LayoutInTransitionError: The recording's state folder is mid-migration.
    """
    result = []
    for name in FINGERPRINT_FILES:
        path = (
            legacy_root_summary(Path(session_dir))
            if name == "summary.md"
            else resolve_relative(Path(session_dir), name)
        )
        try:
            if path is None:
                raise FileNotFoundError(name)
            info = path.lstat()
        except OSError:
            result.append((name, -1, -1))
            continue
        result.append((name, info.st_size, info.st_mtime_ns))
    return tuple(result)


def _section(text: str, heading: str) -> str:
    match = re.search(
        rf"(?ms)^## {re.escape(heading)}[ \t]*\n(.*?)(?=^## |^---|\Z)", text
    )
    return match.group(1) if match else ""


def _owner_names(events) -> set[str]:
    for event in events:
        if event.get("type") == "session_start":
            owners = set()
            values = event.get("mic_speaker_defaults")
            if isinstance(values, list):
                owners.update(normalize_name(v) for v in values if isinstance(v, str))
            identity = event.get("mic_speaker_default_identity")
            if isinstance(identity, str):
                owners.add(normalize_name(identity))
            return owners
    return set()


def _organization(row: Mapping) -> tuple[str, str]:
    """Return a metadata row's bounded ``(organization, role)``, else the empty pair."""
    return _clean_organization(row.get("organization"), row.get("organizationRole"))


def _clean_organization(organization: object, role: object) -> tuple[str, str]:
    """Bound one organization pair; any malformed part falls back to its default."""
    text = (
        organization.strip()
        if isinstance(organization, str)
        and "\n" not in organization
        and "\r" not in organization
        else ""
    )
    if len(text) > MAX_ORGANIZATION_CHARS:
        text = ""
    valid = isinstance(role, str) and role in ORGANIZATION_ROLES
    return text, role if valid else "absent"


def participants_from_snapshot(
    snapshot: Mapping, owners: set[str]
) -> list[Participant]:
    """Participants rows and named speakers, owners and placeholders removed.

    Rows from ``participant_metadata`` carry the organization the owner gave;
    names found only in the transcript carry none.
    """
    found: dict[str, Participant] = {}
    metadata = snapshot.get("participant_metadata")
    rows = metadata.get("participants", []) if isinstance(metadata, Mapping) else []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        name = normalize_name(str(row.get("name") or ""))
        person = str(row.get("member_id") or "")
        if name and name not in owners and not _PLACEHOLDER.match(name):
            organization, role = _organization(row)
            found.setdefault(name, Participant(name, person, organization, role))
    for entry in snapshot.get("effective_transcript", []) or []:
        speaker = entry.get("speaker") if isinstance(entry, Mapping) else None
        name = normalize_name(str(speaker or ""))
        if name and name not in owners and not _PLACEHOLDER.match(name):
            found.setdefault(name, Participant(name))
    return list(found.values())[:MAX_PARTICIPANTS]


def from_snapshot(
    snapshot: Mapping, session_dir: Path, events: list, key: str
) -> Signature:
    """Build a signature from an effective snapshot (pure).

    Args:
        snapshot: The effective snapshot dict of the recording.
        session_dir: The recording directory (for the title fallback).
        events: Its parsed transcript events (title, date, owner names).
        key: Its ``rk:`` key.
    """
    title = title_from_events(events, Path(session_dir).name)
    summary = str(snapshot.get("summary_text") or "")
    from scarecrow.summary_compose import parent_tasks, summary_body

    body = summary_body(summary)
    decisions = []
    for line in _section(body, "Key Points").splitlines():
        match = _KEY_POINT.match(line.strip())
        if match and len(match.group(1).strip()) <= MAX_ITEM_CHARS:
            decisions.append(match.group(1).strip())
    tasks = [text for text, done in parent_tasks(summary) if not done and text]
    passages = sentences(_section(body, "Summary") or body, MAX_ITEM_CHARS)
    annotations = snapshot.get("annotations", []) or []
    contexts = [
        str(a.get("text") or "")
        for a in annotations
        if isinstance(a, Mapping) and str(a.get("tag", "")).upper() == "CONTEXT"
    ]
    transcript = [
        str(e.get("text") or "")
        for e in snapshot.get("effective_transcript", []) or []
        if isinstance(e, Mapping)
    ]
    profile = Profile(
        participants=tuple(participants_from_snapshot(snapshot, _owner_names(events))),
        title_tokens=tuple(dict.fromkeys(tokens(title))),
        context_keywords=tuple(top_keywords(contexts, MAX_CONTEXT_KEYWORDS)),
        transcript_keywords=tuple(top_keywords(transcript, MAX_TRANSCRIPT_KEYWORDS)),
    )
    return Signature(
        recording_key=key,
        title=title,
        date=recording_date(session_dir, events),
        profile=profile,
        decisions=tuple(decisions[:MAX_DECISIONS]),
        open_tasks=tuple(tasks[:MAX_TASKS]),
        passages=tuple(passages[:MAX_PASSAGES]),
        source_sha256=str(snapshot.get("source_digest") or ""),
        projection_digest=str(snapshot.get("projection_digest") or ""),
    )


def _strings(value, limit: int) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(v) for v in value[:limit] if isinstance(v, str))


def parse(value: object) -> Signature | None:
    """Parse a cached signature; ``None`` when it is not the current schema."""
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        return None
    key = value.get("recording_key")
    if not is_recording_key(key):
        return None
    rows = value.get("participants")
    participants = tuple(
        Participant(
            str(r.get("name") or ""),
            str(r.get("person_id") or ""),
            *_clean_organization(r.get("organization"), r.get("organization_role")),
        )
        for r in (rows if isinstance(rows, list) else [])[:MAX_PARTICIPANTS]
        if isinstance(r, dict)
    )
    raw_print = value.get("fingerprint")
    try:
        printed = tuple(tuple(item) for item in raw_print or [])
    except TypeError:
        printed = ()
    return Signature(
        recording_key=key,
        title=str(value.get("title") or ""),
        date=str(value.get("date") or ""),
        profile=Profile(
            participants=participants,
            title_tokens=_strings(value.get("title_tokens"), 40),
            context_keywords=_strings(value.get("context_keywords"), 40),
            transcript_keywords=_strings(value.get("transcript_keywords"), 80),
        ),
        decisions=_strings(value.get("decisions"), MAX_DECISIONS),
        open_tasks=_strings(value.get("open_tasks"), MAX_TASKS),
        passages=_strings(value.get("passages"), MAX_PASSAGES),
        source_sha256=str(value.get("source_sha256") or ""),
        projection_digest=str(value.get("projection_digest") or ""),
        fingerprint=printed,
    )


def read_cached(session_dir: Path) -> Signature | None:
    """Return the cached signature if it is current, else ``None``.

    A recording whose state folder is mid-migration has no trustworthy cache.
    """
    try:
        path = PRIOR_SIGNATURE.at(Path(session_dir))
    except LayoutInTransitionError:
        return None
    try:
        if path.is_symlink() or not path.exists():
            return None
        with path.open("rb") as handle:
            data = handle.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return None
        cached = parse(json.loads(data))
    except (OSError, ValueError):
        return None
    if cached is None or cached.recording_key != recording_key(session_dir):
        return None
    try:
        current = fingerprint(session_dir)
    except LayoutInTransitionError:
        return None
    return cached if cached.fingerprint == current else None


def compute(store, session_dir: Path, *, lock_timeout: float) -> Signature | None:
    """Build the signature from the effective snapshot under the session lock.

    Args:
        store: The ``RecordingDocumentStore`` that owns the library.
        session_dir: The recording directory (its name is the address).
        lock_timeout: Seconds to wait for the recording lock.

    Returns:
        The signature, or ``None`` when the recording has no identity.

    Raises:
        Exception: Whatever the store raises (trashed, locked, conflicted);
            callers treat any failure as "not available".
    """
    from scarecrow.recording_effective_snapshot import effective_snapshot_for_document

    session_dir = Path(session_dir)
    key = recording_key(session_dir)
    if key is None:
        return None
    address = session_dir.name
    session = store.validate_address(address)
    before = fingerprint(session)
    with store._lock_session(session, timeout=lock_timeout):
        doc = store.load_document(address)
        snapshot = effective_snapshot_for_document(doc, session).to_dict()
    result = from_snapshot(snapshot, session, read_events(session), key)
    return Signature(**{**result.__dict__, "fingerprint": before})


def signature_for(store, session_dir: Path, *, lock_timeout: float = 1.0):
    """Return a current signature, computing and caching it when stale.

    Never raises: an unavailable recording returns ``None``.
    """
    cached = read_cached(session_dir)
    if cached is not None:
        return cached
    try:
        result = compute(store, Path(session_dir), lock_timeout=lock_timeout)
    except Exception as exc:  # any store failure means unavailable
        log.info("Prior-context signature unavailable: %s", type(exc).__name__)
        return None
    if result is not None:
        write(session_dir, result)
    return result


def write(session_dir: Path, signature: Signature) -> bool:
    """Persist *signature* best effort; returns whether it was written."""
    data = (json.dumps(signature.to_dict(), ensure_ascii=False) + "\n").encode()
    if len(data) > MAX_BYTES:
        log.warning("Prior-context signature exceeds capacity; not cached")
        return False
    try:
        atomic_write_bytes(PRIOR_SIGNATURE.at(Path(session_dir)), data, mode=0o600)
    except OSError:
        log.warning("Prior-context signature write failed", exc_info=True)
        return False
    return True


def write_after_release(session_dir: Path, store) -> None:
    """Post-Stop hook: refresh the signature; never raises."""
    if store is None:
        return
    try:
        signature_for(store, Path(session_dir), lock_timeout=5.0)
    except Exception:  # best effort, never fails post-processing
        log.warning("Prior-context signature hook failed", exc_info=True)
