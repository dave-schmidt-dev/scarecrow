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

from .attempt_lease import (
    MAX_RETRIES,
    RETRY_SUFFIX,
    attempt_state,
    read_attempt,
)
from .footer import log
from .generation import GenerationAdmission, _journal
from .requests import canonical

__all__ = ["MAX_RETRIES", "retry_failed_admission"]


def retry_failed_admission(
    store, admission: GenerationAdmission
) -> GenerationAdmission | None:
    """Return a derived admission when *admission*'s attempt provably stopped.

    Args:
        store: The recording document store that owns the recording.
        admission: The admission whose previous attempt may have stopped.

    Returns:
        A new admission identical except for its ``-retry-<n>`` id, or ``None``
        when the attempt published, never started, may still be running, or
        the retry budget is spent.
    """
    value = admission.to_dict()
    session = store.validate_address(value["recording_id"])
    admission_id = value["admission_id"]
    target = session / "summary_versions" / admission_id
    if target.exists() or target.is_symlink():
        return None
    journal = _journal(session, admission_id)
    state = attempt_state(journal, read_attempt(journal))
    if state not in ("failed", "interrupted"):
        return None
    match = RETRY_SUFFIX.search(admission_id)
    attempt = int(match.group(1)) + 1 if match else 1
    if attempt > MAX_RETRIES:
        log.warning("Summary retry budget spent: retry_exhausted")
        return None
    base = admission_id[: match.start()] if match else admission_id
    retry_id = f"{base}-retry-{attempt}"
    log.warning("Summary attempt %s earlier; retrying as attempt %d", state, attempt)
    return GenerationAdmission(canonical({**value, "admission_id": retry_id}))
