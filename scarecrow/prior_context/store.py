"""Per-recording link sidecar ``prior_context.json``.

The sidecar belongs to the newer recording and records its decisions about
earlier recordings: ``confirmed`` links feed the summary prompts, ``denied``
and ``removed`` pairs are never suggested again. It lives in the recording
directory, so it moves with every rename, and it is never part of
``transcript.jsonl`` or the recording document, so no digest changes.

Reads fail closed: an absent, oversized, corrupt or foreign file, or one
written for another recording, reads as "no links". A file with an unknown
schema is also refused for writes, so an older build never clobbers a newer
one's data.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.session_layout import PRIOR_CONTEXT

from .identity import is_recording_key, recording_key

log = logging.getLogger(__name__)

FILENAME = PRIOR_CONTEXT.name
SCHEMA = 1
#: Hard size bound for the sidecar, enforced on read and on write.
MAX_BYTES = 64 * 1024
#: Decisions kept per recording (one per earlier recording).
MAX_LINKS = 200
MAX_TITLE_CHARS = 200
MAX_ADDRESS_CHARS = 255
MAX_SIGNALS = 8
MAX_SIGNAL_CHARS = 40

CONFIRMED = "confirmed"
DENIED = "denied"
REMOVED = "removed"
STATES = frozenset({CONFIRMED, DENIED, REMOVED})

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class PriorContextStoreError(ValueError):
    """A write was refused (unknown schema, no identity, bad value, capacity)."""


@dataclass(frozen=True)
class Link:
    """One decision about an earlier recording.

    Attributes:
        target_key: The earlier recording's ``rk:`` key.
        state: ``confirmed``, ``denied`` or ``removed``.
        address: The earlier directory name when decided (a hint only; the
            key is authoritative because directories are renamed).
        title: The earlier title when decided (display hint).
        date: The earlier recording's ISO date (display hint).
        decided_at: ISO timestamp of the decision.
        signals: Signal families that matched (for "why" explanations).
        score: The match score when suggested, 0.0 for manual links.
    """

    target_key: str
    state: str
    address: str = ""
    title: str = ""
    date: str = ""
    decided_at: str = ""
    signals: tuple[str, ...] = ()
    score: float = 0.0

    def to_dict(self) -> dict:
        """Return the sidecar record for this link."""
        return {
            "target_key": self.target_key,
            "target_hint": {
                "address": self.address,
                "title": self.title,
                "date": self.date,
            },
            "state": self.state,
            "decided_at": self.decided_at,
            "signals": list(self.signals),
            "score": self.score,
        }


@dataclass(frozen=True)
class LinkSet:
    """All decisions recorded by one recording."""

    recording_key: str | None = None
    links: tuple[Link, ...] = field(default_factory=tuple)

    def confirmed(self) -> list[Link]:
        """Confirmed links in decision order."""
        return [link for link in self.links if link.state == CONFIRMED]

    def decided_keys(self) -> frozenset[str]:
        """Every earlier key with any decision (never re-suggested)."""
        return frozenset(link.target_key for link in self.links)

    def get(self, target_key: str) -> Link | None:
        """Return the decision about *target_key*, if any."""
        return next((x for x in self.links if x.target_key == target_key), None)


def _lock_for(session_dir: Path) -> threading.Lock:
    key = str(Path(session_dir).absolute())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _bounded(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch for ch in value if ch.isprintable())
    return cleaned[:limit]


def _parse_link(raw: object) -> Link | None:
    if not isinstance(raw, dict):
        return None
    key = raw.get("target_key")
    state = raw.get("state")
    if not is_recording_key(key) or type(state) is not str or state not in STATES:
        return None
    hint = raw.get("target_hint")
    hint = hint if isinstance(hint, dict) else {}
    signals = raw.get("signals")
    signals = signals if isinstance(signals, list) else []
    score = raw.get("score")
    return Link(
        target_key=key,
        state=state,
        address=_bounded(hint.get("address"), MAX_ADDRESS_CHARS),
        title=_bounded(hint.get("title"), MAX_TITLE_CHARS),
        date=_bounded(hint.get("date"), 32),
        decided_at=_bounded(raw.get("decided_at"), 40),
        signals=tuple(
            _bounded(s, MAX_SIGNAL_CHARS) for s in signals[:MAX_SIGNALS] if s
        ),
        score=float(score)
        if isinstance(score, int | float) and not isinstance(score, bool)
        else 0.0,
    )


def _read_raw(session_dir: Path) -> tuple[str, dict | None]:
    """Return ``(status, value)``; status is absent, corrupt, unknown or ok."""
    path = PRIOR_CONTEXT.at(Path(session_dir))
    try:
        if path.is_symlink() or not path.exists():
            return ("absent" if not path.is_symlink() else "corrupt"), None
        with path.open("rb") as handle:
            data = handle.read(MAX_BYTES + 1)
    except OSError:
        return "corrupt", None
    if len(data) > MAX_BYTES:
        return "corrupt", None
    try:
        value = json.loads(data)
    except ValueError:
        return "corrupt", None
    if not isinstance(value, dict):
        return "corrupt", None
    if value.get("schema") != SCHEMA:
        return "unknown", None
    return "ok", value


def read_links_with_status(session_dir: Path | str) -> tuple[str, LinkSet]:
    """Read the recording's decisions and report sidecar status.

    Returns:
        A ``(status, link_set)`` pair. ``"partial"`` retains valid rows from
        a malformed links array while disclosing that rows were dropped.
    """
    session_dir = Path(session_dir)
    status, value = _read_raw(session_dir)
    own = recording_key(session_dir)
    if own is None:
        return "no_identity", LinkSet(None)
    if status == "absent":
        return "absent", LinkSet(own)
    if status != "ok" or value is None:
        if status in {"corrupt", "unknown"}:
            log.warning("Ignoring prior-context sidecar: %s", status)
        return status, LinkSet(own)
    if value.get("recording_key") != own:
        log.warning("Ignoring prior-context sidecar: identity mismatch")
        return "foreign", LinkSet(own)
    raw_links = value.get("links")
    partial = not isinstance(raw_links, list) or len(raw_links) > MAX_LINKS
    links: dict[str, Link] = {}
    for raw in raw_links[:MAX_LINKS] if isinstance(raw_links, list) else []:
        link = _parse_link(raw)
        if link is None or link.target_key == own or link.target_key in links:
            partial = True
            continue
        links[link.target_key] = link
    return ("partial" if partial else "ok"), LinkSet(own, tuple(links.values()))


def read_links(session_dir: Path | str) -> LinkSet:
    """Read the recording's decisions, failing closed to "no links".

    Args:
        session_dir: The (newer) recording directory.

    Returns:
        The decisions, or an empty :class:`LinkSet` when the sidecar is
        absent, corrupt, of an unknown schema or bound to another recording.
    """
    return read_links_with_status(session_dir)[1]


def _encode(link_set: LinkSet) -> bytes:
    payload = {
        "schema": SCHEMA,
        "recording_key": link_set.recording_key,
        "links": [link.to_dict() for link in link_set.links],
    }
    return (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=1) + "\n"
    ).encode("utf-8")


def _write_decision(
    session_dir: Path, link: Link, *, preserve_terminal: bool
) -> tuple[LinkSet, bool]:
    """Write under the canonical lock; return the updated set and write flag."""
    with _lock_for(session_dir):
        status, _ = _read_raw(session_dir)
        if status == "unknown":
            raise PriorContextStoreError("unknown_schema")
        current = read_links(session_dir)
        if current.recording_key is None:
            raise PriorContextStoreError("no_recording_identity")
        if link.target_key == current.recording_key:
            raise PriorContextStoreError("self_link")
        existing = current.get(link.target_key)
        if (
            preserve_terminal
            and existing is not None
            and existing.state in (DENIED, REMOVED)
        ):
            return current, False
        normalized = _parse_link(link.to_dict())
        assert normalized is not None  # validated by the public caller
        links = [x for x in current.links if x.target_key != link.target_key]
        links.append(normalized)
        if len(links) > MAX_LINKS:
            raise PriorContextStoreError("capacity")
        result = LinkSet(current.recording_key, tuple(links))
        data = _encode(result)
        if len(data) > MAX_BYTES:
            raise PriorContextStoreError("capacity")
        atomic_write_bytes(PRIOR_CONTEXT.at(session_dir), data, mode=0o600)
        return result, True


def record_decision(session_dir: Path | str, link: Link) -> LinkSet:
    """Record or replace the decision about ``link.target_key``.

    A later decision about the same pair replaces the earlier one (so a
    removed link stays out, and a re-confirmed link moves to the end).

    Args:
        session_dir: The (newer) recording directory owning the sidecar.
        link: The decision to persist.

    Returns:
        The persisted decisions.

    Raises:
        PriorContextStoreError: The recording has no stable identity, the
            link is invalid or self-referential, the sidecar has an unknown
            schema, or the result would exceed :data:`MAX_LINKS` or
            :data:`MAX_BYTES`.
    """
    session_dir = Path(session_dir)
    if not is_recording_key(link.target_key) or link.state not in STATES:
        raise PriorContextStoreError("invalid_link")
    return _write_decision(session_dir, link, preserve_terminal=False)[0]


def record_automatic_confirmation(session_dir: Path | str, link: Link) -> bool:
    """Confirm a link unless a user denied or removed it, atomically.

    The earlier state check and sidecar write share the same per-recording
    lock, so a concurrent explicit denial or removal cannot be overwritten by
    background series resolution.
    """
    session_dir = Path(session_dir)
    if not is_recording_key(link.target_key) or link.state != CONFIRMED:
        raise PriorContextStoreError("invalid_automatic_confirmation")
    return _write_decision(session_dir, link, preserve_terminal=True)[1]


def undo_inherited_remove(
    session_dir: Path | str,
    *,
    expected_recording_key: str,
    target_key: str,
    expected_decided_at: str,
) -> tuple[LinkSet, bool]:
    """Remove a root removed tombstone to restore an inherited link.

    Under lock, validates that the recording identity matches, the target
    is currently removed with the expected receipt timestamp, and removes
    the tombstone without persisting any direct confirmation.
    """
    session_dir = Path(session_dir)
    if not is_recording_key(target_key):
        raise PriorContextStoreError("invalid_key")
    with _lock_for(session_dir):
        status, _ = _read_raw(session_dir)
        if status == "unknown":
            raise PriorContextStoreError("unknown_schema")
        current = read_links(session_dir)
        if current.recording_key is None:
            raise PriorContextStoreError("no_recording_identity")
        if expected_recording_key != current.recording_key:
            raise PriorContextStoreError("recording_changed")
        existing = current.get(target_key)
        if existing is None or existing.state != REMOVED:
            raise PriorContextStoreError("stale")
        if expected_decided_at and existing.decided_at != expected_decided_at:
            raise PriorContextStoreError("stale")
        remaining = tuple(x for x in current.links if x.target_key != target_key)
        result = LinkSet(current.recording_key, remaining)
        data = _encode(result)
        atomic_write_bytes(PRIOR_CONTEXT.at(session_dir), data, mode=0o600)
        return result, True
