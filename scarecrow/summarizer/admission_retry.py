"""Bounded re-admission after a summary attempt ended in a journaled failure.

An admission's call journal is append-only evidence and its id is also the
version id, so a failed attempt is never reopened. ``generate_summary_version``
therefore answers ``incomplete_admission`` for every later call with the same
admission. When the journal ends in a terminal ``failed`` record and no bundle
was published, the attempt provably stopped, so a copy of the same frozen
admission under a derived ``-retry-<n>`` id may run. A journal without a
terminal record may still be in flight and is left alone.
"""

from __future__ import annotations

import re

from .footer import log
from .generation import GenerationAdmission, _journal
from .requests import canonical

MAX_RETRIES = 3
_RETRY_SUFFIX = re.compile(r"-retry-(\d+)$")


def retry_failed_admission(
    store, admission: GenerationAdmission
) -> GenerationAdmission | None:
    """Return a derived admission when *admission* ended in a journaled failure.

    Args:
        store: The recording document store that owns the recording.
        admission: The admission whose previous attempt may have failed.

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
    if not journal.path.exists():
        return None
    records = journal.read()
    if not records or records[-1].get("kind") != "failed":
        return None
    match = _RETRY_SUFFIX.search(admission_id)
    attempt = int(match.group(1)) + 1 if match else 1
    if attempt > MAX_RETRIES:
        log.warning("Summary retry budget spent: retry_exhausted")
        return None
    base = admission_id[: match.start()] if match else admission_id
    retry_id = f"{base}-retry-{attempt}"
    log.warning("Summary attempt failed earlier; retrying as attempt %d", attempt)
    return GenerationAdmission(canonical({**value, "admission_id": retry_id}))
