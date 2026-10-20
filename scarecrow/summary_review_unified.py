"""Unified summary/task decision loop and verified generated row identities."""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scarecrow import summary_review as review
from scarecrow.pipeline import (
    NativePipelineControlRequestedError,
    NativePipelineIncompleteError,
)

log = logging.getLogger(__name__)


# ----------------------------------------------------- one-decision review


@dataclass(frozen=True, slots=True)
class UnifiedReviewOutcome:
    """Reviewed version path, final task rows and the last substitutions."""

    summary_path: Path
    tasks: list[dict[str, Any]]
    substitutions: list[dict[str, str]]
    review_timed_out: bool = False


def _regenerate(regenerate_fn, rounds, attempt, parent) -> Path | None:
    """Run one targeted regenerate; any failure returns None, never a retry."""
    try:
        path = regenerate_fn(rounds, attempt, parent)
    except NativePipelineControlRequestedError:
        raise
    except Exception as exc:
        log.warning("Summary correction failed (%s)", type(exc).__name__)
        return None
    return path if path is not None and path.exists() else None


def review_summary_and_tasks(
    summary_path: Path,
    *,
    request_decision,
    regenerate_fn,
    task_root: Path,
    roster=(),
    notes=(),
    store=None,
    recording_id=None,
    expected_revision=None,
    admission_id=None,
    html_renderer=None,
    pdf_adapter=None,
    warn=log.warning,
) -> UnifiedReviewOutcome:
    """Review the summary and its tasks through one decision per round.

    Round 0 seeds rows from the explicit TASK notes of ``task_root``'s
    transcript and the summary's action items, reconciled against ``roster``,
    ``notes`` and the summary body. For each answer:

    * a value that does not parse re-asks with ``notice: "correction_failed"``;
    * no ``tasks`` keeps the current rows, ``tasks: []`` removes them all, and
      row edits apply with no model call; ``summary`` publishes a human body;
    * ``accept`` finishes with those rows (``feedback`` is ignored);
    * ``edit`` whose whole ``feedback`` only says no tasks are wanted
      ("No tasks needed") removes every row with no model call and re-asks;
    * ``edit`` with ``feedback`` calls ``regenerate_fn(rounds, attempt,
      parent)`` once, replaces the generated rows with the new summary's
      action items (TASK notes are not re-read, and a removed row never
      returns), keeps the other rows, reconciles and re-asks; when that leaves
      no task, *warn* gets a content-free count. A failed regenerate keeps the
      prior summary and tasks and re-asks with ``notice: "correction_failed"``;
      nothing retries automatically.

    ``substitutions`` lists every distinct spelling change reconciliation made
    during the review. ``request_decision`` receives ``request_id=str(round)``,
    a new round for every ask; the caller maps it into its namespace. Expiry
    keeps the last model-generated version and its own action items, discarding
    unaccepted row and human body edits; an explicit rejection still raises
    :class:`NativePipelineIncompleteError`.
    """
    from scarecrow.review_rows import (
        is_no_tasks_correction,
        parse_review_value,
        row_key,
        settle_rows,
    )
    from scarecrow.rich_transcript.review_items import bind_rows, collect_rows

    root = review._review_root(summary_path, store, recording_id)
    names = {"roster": list(roster), "notes": list(notes)}

    def collect(path: Path, explicit: bool) -> list[dict[str, Any]]:
        return collect_rows(task_root, path, explicit=explicit)

    def body_of(path: Path) -> str:
        return review._display_summary_body(review._load_summary_parts(path)[0])

    rows, substitutions = settle_rows(
        collect(summary_path, True), body=body_of(summary_path), **names
    )
    rounds: list[str] = []
    dropped: set[str] = set()
    notice, manual, round_no = None, False, 0
    generated_path = summary_path
    while True:
        result = request_decision(
            "summary",
            review.REVIEW_PROMPT,
            request_id=str(round_no),
            options=("accept", "edit"),
            context={
                "summary": body_of(summary_path),
                "tasks": [dict(row) for row in rows],
                "substitutions": substitutions,
                "notice": notice,
                "round": round_no,
            },
        )
        attempt, round_no = round_no, round_no + 1
        if result is None:
            return UnifiedReviewOutcome(
                generated_path, collect(generated_path, False), substitutions, True
            )
        if not result.accepted:
            raise NativePipelineIncompleteError("summary review was not accepted")
        answer = parse_review_value(result.value, result.note, rows)
        notice = review.CORRECTION_FAILED if answer is None else None
        if answer is None:
            continue
        edited = rows if answer.tasks is None else answer.tasks
        no_tasks = answer.action == "edit" and is_no_tasks_correction(answer.feedback)
        if no_tasks:
            edited = []
        path = summary_path
        if answer.summary:
            parent, input_digest = _freeze_review(
                path, store, recording_id, expected_revision
            )
            path, _selection = review._human_child(
                path,
                answer.summary,
                store=store,
                recording_id=recording_id,
                expected_revision=expected_revision,
                admission_id=f"{admission_id}-{attempt}",
                parent_identity=parent,
                input_digest=input_digest,
                select=False,
                html_renderer=html_renderer,
                pdf_adapter=pdf_adapter,
            )
        corrected = answer.action == "edit" and bool(answer.feedback) and not no_tasks
        candidates = edited
        if corrected:
            regenerated = _regenerate(
                regenerate_fn, [*rounds, answer.feedback], attempt, path
            )
            if regenerated is None:
                notice = review.CORRECTION_FAILED
                continue
            review._review_root(regenerated, store, recording_id)
            path = generated_path = regenerated
            rounds.append(answer.feedback)
            candidates = [row for row in edited if row["source"] != "generated"]
            candidates += collect(path, False)
        dropped |= {row_key(row) for row in rows} - {row_key(row) for row in edited}
        summary_path, manual = path, manual or bool(answer.summary)
        settled, found = settle_rows(
            candidates, body=body_of(path), dropped=dropped, **names
        )
        substitutions += [item for item in found if item not in substitutions]
        if corrected and edited and not settled:
            warn(f"Task corrections removed all {len(edited)} task(s).")
        rows = bind_rows(settled, path)
        if answer.action == "accept":
            review._save_summary_review(
                root,
                status="edited" if rounds or manual else "accepted",
                feedback_rounds=rounds or None,
            )
            return UnifiedReviewOutcome(summary_path, rows, substitutions)
        review._save_summary_review(
            root, status="editing", feedback_rounds=rounds or None
        )


def _freeze_review(summary_path, store, recording_id, expected_revision):
    if store is None:
        return None, None
    from scarecrow.summarizer.targeted_edits import freeze_parent

    _, identity = freeze_parent(store.validate_address(recording_id), summary_path)
    snapshot = store.snapshot_for_job(recording_id, expected_revision)
    return identity, snapshot.input_digest
