"""Recall the organization the owner gave a person in an earlier recording.

Organization is per-recording metadata (``participant_metadata``), never part
of the voice library. When the owner adds a recognized speaker to Participants
during a live recording, this lookup finds what the owner entered for the same
person before, newest recording first, from each recording's derived
``prior_signature.json``.

Privacy: names and organizations are never logged; only counts are.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path

from scarecrow.prior_context import library, signature
from scarecrow.prior_context.identity import recording_key
from scarecrow.prior_context.text import normalize_name

log = logging.getLogger(__name__)

DEFAULT_DEADLINE_S = 2.0
_MAX_LOCK_WAIT_S = 1.0
_MIN_LOCK_WAIT_S = 0.05


def _result(
    *,
    found: bool = False,
    organization: str = "",
    role: str = "absent",
    key: str = "",
    complete: bool = True,
) -> dict:
    return {
        "found": found,
        "organization": organization,
        "organizationRole": role,
        "recording_key": key,
        "complete": complete,
    }


def _signature_of(store, path: Path, deadline: float, clock: Callable[[], float]):
    """Return a recording's current signature, or ``None`` when unavailable."""
    cached = signature.read_cached(path)
    if cached is not None:
        return cached
    remaining = max(_MIN_LOCK_WAIT_S, deadline - clock())
    return signature.signature_for(
        store, path, lock_timeout=min(_MAX_LOCK_WAIT_S, remaining)
    )


def recall_organization(
    store,
    current_session: Path,
    name: str,
    *,
    deadline_s: float = DEFAULT_DEADLINE_S,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Find the newest earlier organization entered for the person *name*.

    Earlier recordings are walked newest first (the current recording is never
    read). A person matches on the normalized name (case-insensitive,
    whitespace-collapsed, trimmed). The first participant row carrying an
    organization or a role other than ``absent`` wins; rows without either are
    skipped in favour of older recordings. A recording that cannot be read is
    skipped; this function never raises for one.

    Args:
        store: The library's ``RecordingDocumentStore``.
        current_session: The live recording's directory.
        name: The participant name to look up.
        deadline_s: Wall-clock budget for the whole lookup.
        clock: Monotonic clock (tests inject one).

    Returns:
        ``{"found", "organization", "organizationRole", "recording_key",
        "complete"}``. When nothing matches, ``found`` is false with an empty
        organization and role ``absent``; ``complete`` is false when the
        deadline ended the search before every recording was read.
    """
    deadline = clock() + deadline_s
    target = normalize_name(name)
    current = Path(current_session)
    if not target:
        return _result()
    try:
        own = recording_key(current)
        # The scan shares this lookup's deadline instead of its own budget.
        paths, listed_all, _examined = library._pool_scan(
            Path(store.recordings_root), current, deadline=deadline, clock=clock
        )
    except Exception:
        log.warning("Organization recall could not list recordings", exc_info=True)
        return _result(complete=False)
    examined = unavailable = 0
    complete = listed_all
    for path in paths:
        if clock() >= deadline:
            complete = False
            break
        try:
            if library.eligibility_reason(store, path) != "eligible":
                unavailable += 1
                continue
            sig = _signature_of(store, path, deadline, clock)
        except Exception:  # a bad recording never fails the lookup
            unavailable += 1
            continue
        if clock() > deadline:
            # A slow rebuild finished past the budget: report a partial search.
            complete = False
        if sig is None or sig.recording_key == own:
            unavailable += 1
            continue
        examined += 1
        for person in sig.profile.participants:
            if normalize_name(person.name) != target:
                continue
            if person.organization or person.organization_role != "absent":
                log.info(
                    "Organization recall found a match (examined=%d skipped=%d)",
                    examined,
                    unavailable,
                )
                return _result(
                    found=True,
                    organization=person.organization,
                    role=person.organization_role,
                    key=sig.recording_key,
                )
    log.info(
        "Organization recall found nothing (examined=%d skipped=%d complete=%s)",
        examined,
        unavailable,
        complete,
    )
    return _result(complete=complete)
