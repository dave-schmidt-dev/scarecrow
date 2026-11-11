"""Bounded re-admission after a summary attempt failed or its worker died.

An admission's call journal is append-only evidence and its id is also the
version id, so a stopped attempt is never reopened. ``generate_summary_version``
therefore answers with a typed non-ok code for every later call with the same
admission. When no bundle was published and the attempt provably stopped, a
copy of the same frozen admission under a derived ``-retry-<n>`` id may run.
An attempt provably stopped when its journal ends in a terminal ``failed``
record, or when it has no terminal record (or a torn last line) and its worker
lease is free (``attempt_lease``). An attempt whose lease is held, or that
predates leases, may still be in flight and is left alone.
"""

from __future__ import annotations

from scarecrow.session_layout import SUMMARY_REQUESTS, SUMMARY_VERSIONS

from .attempt_lease import (
    MAX_RETRIES,
    RETRY_SUFFIX,
    attempt_state,
    read_attempt,
)
from .footer import log
from .generation import GenerationAdmission, _journal
from .requests import canonical, safe_id

__all__ = ["MAX_RETRIES", "retry_failed_admission"]


def retry_failed_admission(
    store, admission: GenerationAdmission
) -> GenerationAdmission | None:
    """Return the admission the next run should use when *admission* moved on.

    The pipeline checkpoint can still name an earlier attempt after a later
    retry started (it is rewritten only at step boundaries), so this first
    walks forward to the newest ``-retry-<n>`` that already started.

    Args:
        store: The recording document store that owns the recording.
        admission: The admission the caller would otherwise run.

    Returns:
        A derived ``-retry-<n>`` admission when the newest attempt provably
        stopped and the budget allows; the newest attempt's admission when it
        is newer than *admission*; otherwise ``None`` (published, never
        started, may still be running, or the retry budget is spent).
    """
    value = admission.to_dict()
    session = store.validate_address(value["recording_id"])
    match = RETRY_SUFFIX.search(value["admission_id"])
    number = int(match.group(1)) if match else 0
    base = value["admission_id"][: match.start()] if match else value["admission_id"]
    latest = number
    while latest < MAX_RETRIES and _started(session, _attempt_id(base, latest + 1)):
        latest += 1
    current = (
        admission
        if latest == number
        else GenerationAdmission(
            canonical({**value, "admission_id": _attempt_id(base, latest)})
        )
    )
    retry = _next_attempt(session, current, base, latest)
    if retry is not None:
        return retry
    return None if latest == number else current


def _attempt_id(base: str, number: int) -> str:
    return base if number == 0 else f"{base}-retry-{number}"


def _started(session, attempt_id: str) -> bool:
    versions = SUMMARY_VERSIONS.at(session)
    requests = SUMMARY_REQUESTS.at(session)
    return (versions / attempt_id).exists() or (
        requests / (safe_id(attempt_id) + ".jsonl")
    ).exists()


def _next_attempt(session, admission, base, number):
    value = admission.to_dict()
    target = SUMMARY_VERSIONS.at(session) / value["admission_id"]
    if target.exists() or target.is_symlink():
        return None
    journal = _journal(session, value["admission_id"])
    state = attempt_state(journal, read_attempt(journal))
    if state not in ("failed", "interrupted"):
        return None
    if number + 1 > MAX_RETRIES:
        log.warning("Summary retry budget spent: retry_exhausted")
        return None
    log.warning("Summary attempt %s earlier; retrying as attempt %d", state, number + 1)
    return GenerationAdmission(
        canonical({**value, "admission_id": _attempt_id(base, number + 1)})
    )
