"""Why a summary did not finish: one closed code-to-phrase table (audit C12).

Every reason that ends summary generation without a selected version has a
stable code and one fixed, content-free phrase. The phrase is what the Process
step shows, what progress messages say and what logs record; it never carries
transcript, summary, path or exception text. Unknown codes read as
``generation_failed``.
"""

from __future__ import annotations

from contextvars import ContextVar

from .footer import log

REASONS: dict[str, str] = {
    # The model ran and its reply was unusable.
    "truncated_output": "the model reply was cut off at its length limit",
    "missing_sections": "the model reply had no Summary section",
    "empty_generation": "the model returned no summary text",
    "generation_timeout": "the summary model timed out",
    "generation_failed": "the summary model failed",
    # An earlier attempt for the same admission already started.
    "failed_admission": "an earlier attempt failed; process again to retry",
    "interrupted_admission": "an earlier attempt was interrupted; "
    "process again to retry",
    "incomplete_admission": "an earlier attempt did not finish and cannot be "
    "retried automatically",
    "generation_in_progress": "another summary attempt is already running",
    "retry_exhausted": "every summary retry has been used",
    # Selection and guarded state.
    "selection_rejected": "the new summary could not be selected",
    "owner_edits_rebase": "your summary edits need an explicit rebase first",
    # Nothing could start.
    "admission_required": "a qualified summary admission is required",
    "owner_required": "the summary model is not available",
    "transcript_required": "the original transcript is missing",
    "legacy_generation_failed": "the legacy summarizer produced no summary",
}

_last_reason: ContextVar[str | None] = ContextVar(
    "summary_incomplete_reason", default=None
)


def reason_code(code: object) -> str:
    """Return *code* if it is a known reason, else ``generation_failed``."""
    return code if isinstance(code, str) and code in REASONS else "generation_failed"


def reason_phrase(code: object) -> str:
    """Return the fixed phrase for *code* (``generation_failed`` if unknown)."""
    return REASONS[reason_code(code)]


def note_unavailable(code: str, progress=None) -> None:
    """Record why a summary call returned None, then log and report it.

    Returns None so callers can ``return note_unavailable(...)``.
    """
    code = reason_code(code)
    _last_reason.set(code)
    log.warning("Summary generation unavailable: %s", code)
    if progress:
        progress(f"Generation unavailable: {REASONS[code]}")


def clear_unavailable() -> None:
    """Forget any reason recorded by an earlier call in this context."""
    _last_reason.set(None)


def last_unavailable_reason(default: str = "generation_failed") -> str:
    """Return the reason the newest summary call in this context returned None."""
    return _last_reason.get() or default
