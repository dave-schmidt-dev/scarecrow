"""Worker lease and state for one summary generation attempt.

The worker running an admission holds an exclusive ``flock`` on
``summary_requests/<id>.lease`` from before its ``admitted`` record until after
its terminal record. The kernel drops that lock when the process dies, so a
journal with no terminal record (or a torn last line) whose lease is free
belongs to a crashed attempt and may be retried under a derived id. The lock
lives on its own file because every ``RequestJournal.append`` takes a fresh
``flock`` on the journal. Journals written before leases existed have no lease
file and are never treated as stale: an old worker may still own them.
"""

from __future__ import annotations

import fcntl
import os
import re

from .requests import RequestJournal

MAX_RETRIES = 3
RETRY_SUFFIX = re.compile(r"-retry-(\d+)$")
LEASE_SUFFIX = ".lease"


def lease_path(journal: RequestJournal):
    """Return the lease file beside *journal*."""
    return journal.path.with_suffix(LEASE_SUFFIX)


def acquire_lease(journal: RequestJournal) -> int | None:
    """Take the attempt lease, or return None while another worker holds it.

    The caller owns the returned descriptor and must close it after the
    attempt's terminal record is durable.
    """
    fd = os.open(
        lease_path(journal),
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_attempt(journal: RequestJournal) -> list[dict] | None:
    """Return the journal records, ``[]`` when absent, or None on a torn tail."""
    if not journal.path.exists():
        return []
    try:
        return journal.read()
    except ValueError as exc:
        if exc.args[:1] != ("incomplete_journal",):
            raise
        return None


def attempt_state(journal: RequestJournal, records: list[dict] | None) -> str:
    """Classify an attempt from its *records* (``read_attempt``) and lease.

    Returns:
        ``"none"`` (never admitted), ``"published"``, ``"failed"``,
        ``"running"`` (lease held), ``"interrupted"`` (no terminal record and
        a free lease), or ``"unleased"`` (no terminal record and no lease).
    """
    if records == []:
        return "none"
    if records is not None:
        if any(record.get("kind") == "published" for record in records):
            return "published"
        if records[-1].get("kind") == "failed":
            return "failed"
    try:
        fd = os.open(lease_path(journal), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return "unleased"
    except OSError:
        # Unreadable or a symlink: never call it stale.
        return "running"
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return "running"
    finally:
        os.close(fd)
    return "interrupted"


def retry_budget_spent(admission_id: str) -> bool:
    """Return True when *admission_id* is already the last permitted retry."""
    match = RETRY_SUFFIX.search(admission_id)
    return bool(match) and int(match.group(1)) >= MAX_RETRIES


def existing_attempt_code(state: str, admission_id: str) -> str:
    """Return the outcome code for an admission whose attempt already started."""
    if state == "running":
        return "generation_in_progress"
    if state in ("failed", "interrupted") and retry_budget_spent(admission_id):
        return "retry_exhausted"
    if state in ("failed", "interrupted"):
        return state + "_admission"
    return "incomplete_admission"
