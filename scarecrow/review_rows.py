"""Task rows, answer parsing and journal supersession for the one-decision review.

A review row is ``{text, owner, source}``: ``source`` is ``explicit`` (a TASK
note), ``generated`` (the summary's action items) or ``reviewed`` (the owner's
own text). The module imports nothing from the pipeline at load time so
``pipeline`` -> ``summary_review`` -> ``review_rows`` cannot cycle.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ACTIONS = frozenset({"accept", "edit"})
_OWNER_LINE = re.compile(r"\((?P<owner>[^()]+)\)\s+(?P<text>\S.*)")
_LEGACY_REVIEW_ID = re.compile(r"review-[0-9a-f]{64}")
_TASK_NOUN = r"(?:tasks?|action items?|to ?dos?|follow ?ups?)"
_NO_TASKS = re.compile(
    rf"(?:there (?:are|were) )?(?:no|zero) {_TASK_NOUN}"
    r"(?: (?:are |were )?(?:needed|required|necessary|here|today"
    r"|for this (?:call|meeting|recording|session)))?"
    rf"|(?:remove|clear|delete|drop) (?:all )?(?:(?:the|of the) )?{_TASK_NOUN}"
)


@dataclass(frozen=True, slots=True)
class ReviewAnswer:
    """One parsed unified review value; ``tasks=None`` keeps the current rows."""

    action: str
    feedback: str = ""
    tasks: list[dict[str, Any]] | None = None
    summary: str = ""


def _clean(text: str) -> str:
    return " ".join(text.split())


def is_no_tasks_correction(text: str | None) -> bool:
    """Return True when a whole correction says only that no tasks are wanted.

    Case and punctuation are ignored, but the phrase must be the entire text
    ("No tasks needed.", "remove all tasks"), so a correction that names a
    task or says anything else ("no tasks for Bob") never clears the list.
    """
    words = _clean(re.sub(r"[^\w\s]", " ", (text or "").casefold()))
    return bool(words) and _NO_TASKS.fullmatch(words) is not None


def task_row(line: str, source: str) -> dict[str, Any]:
    """Split one ``(Owner) text`` action-item line into a review row."""
    line = _clean(line)
    match = _OWNER_LINE.fullmatch(line)
    if match is None:
        return {"text": line, "owner": None, "source": source}
    return {"text": match["text"], "owner": match["owner"].strip(), "source": source}


def task_line(row: dict[str, Any]) -> str:
    """Return the action-item line of one review row."""
    return f"({row['owner']}) {row['text']}" if row.get("owner") else row["text"]


def row_key(row: dict[str, Any]) -> str:
    """Return the normalized task text that identifies a row across rounds."""
    from scarecrow.task_review import _normalize_action_item

    return _normalize_action_item(row["text"])


def _submitted_row(item: object, current: list[dict[str, Any]]):
    """Parse one submitted row; a row equal to a current one keeps its source."""
    if isinstance(item, str):
        row = task_row(item, "reviewed")
    elif isinstance(item, dict):
        text, owner = item.get("text"), item.get("owner")
        if not isinstance(text, str) or not isinstance(owner, (str, type(None))):
            return None
        if "done" in item and type(item["done"]) is not bool:
            return None
        owner = _clean(re.sub(r"[()]", " ", owner or ""))
        row = {"text": _clean(text), "owner": owner or None, "source": "reviewed"}
    else:
        return None
    from scarecrow.rich_transcript.review_items import submitted_identity

    verified = submitted_identity(item, current)
    if verified is not None:
        return verified
    if isinstance(item, dict) and type(item.get("done")) is bool:
        row["done"] = item["done"]
    for prior in current:
        if (prior["text"], prior["owner"]) == (row["text"], row["owner"]):
            return {**row, "source": prior["source"]}
    return row


def parse_review_value(
    value: object, note: str | None = None, current=()
) -> ReviewAnswer | None:
    """Parse one unified review value, or return None when it does not parse.

    ``value`` is the ``{action, feedback, tasks?, summary?}`` object or its
    JSON text; ``null`` fields count as absent. A bare ``"accept"`` or
    ``"edit"`` (the pre-A1 client) carries the replacement body or the
    corrections in ``note``. Submitted rows are ``{text, owner}`` objects or
    ``(Owner) text`` strings; one equal to a ``current`` row keeps its source,
    any other is the owner's own (``reviewed``).
    """
    if isinstance(value, str):
        action = value.strip().casefold()
        if action in _ACTIONS:
            text = (note or "").strip()
            if action == "edit":
                return ReviewAnswer("edit", feedback=text)
            return ReviewAnswer("accept", summary=text)
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    action, feedback, summary, raw = (
        value.get(key) for key in ("action", "feedback", "summary", "tasks")
    )
    if (
        not isinstance(action, str)
        or action.casefold() not in _ACTIONS
        or not isinstance(feedback, (str, type(None)))
        or not isinstance(summary, (str, type(None)))
        or not isinstance(raw, (list, type(None)))
    ):
        return None
    tasks = None
    if raw is not None:
        rows = [_submitted_row(item, list(current)) for item in raw]
        if any(row is None for row in rows):
            return None
        tasks = [row for row in rows if row["text"]]
    return ReviewAnswer(
        action.casefold(), (feedback or "").strip(), tasks, (summary or "").strip()
    )


def review_name_sources(
    session_dir: Path, events: list[dict]
) -> tuple[list[str], list[str]]:
    """Return ``(roster, notes)`` for task-name reconciliation.

    The roster is the live participants roster plus the names of the latest
    Speakers note; the notes are the active Context note texts.
    """
    from scarecrow.annotations import project_annotations
    from scarecrow.diarizer.speakers_note import (
        find_last_speakers_note_text,
        speakers_note_homes,
    )
    from scarecrow.live_speaker_labels import read_ops
    from scarecrow.live_speaker_roster import current_members

    roster = [
        str(member["name"]) for member in current_members(read_ops(session_dir)[0])
    ]
    speakers = find_last_speakers_note_text(events) or ""
    roster += [name for name, _home in speakers_note_homes(speakers)]
    notes = [
        str(event.get("text", ""))
        for event in project_annotations(events)
        if event.get("type") == "note"
        and str(event.get("tag", "")).upper() == "CONTEXT"
    ]
    return roster, notes


def supersede_legacy_review_requests(session_dir: Path, superseded_by: str):
    """Withdraw pending pre-A1 review requests in favor of one v2 request.

    Pre-A1 native reviews asked a summary and then a task decision under
    ``review-<sha256>`` ids. A pending one moves to the journal's
    ``superseded/`` folder with ``superseded_by``, so the durable adapter no
    longer replays it. Resolved pre-A1 answers stay put: no v2 id matches them.
    Returns the withdrawn request ids.
    """
    from scarecrow.decision_runtime import DurableDecisionAdapter
    from scarecrow.native_runtime.summary_admission import atomic_json

    journal = session_dir / DurableDecisionAdapter.JOURNAL_DIR
    withdrawn: list[str] = []
    for path in sorted(journal.glob("review-*.json")) if journal.is_dir() else ():
        if not _LEGACY_REVIEW_ID.fullmatch(path.stem):
            continue
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(request, dict) or request.get("kind") not in {
            "summary",
            "task",
        }:
            continue
        (journal / "superseded").mkdir(exist_ok=True)
        atomic_json(
            journal / "superseded" / path.name,
            {**request, "superseded_by": superseded_by},
        )
        path.unlink(missing_ok=True)
        withdrawn.append(path.stem)
    return withdrawn


def settle_rows(rows, *, body, roster, notes, dropped=frozenset()):
    """Reconcile model and note rows, drop removed rows, merge duplicates.

    The owner's own rows (``reviewed``) stay verbatim: reconciliation only
    rewrites spellings that the model or a note produced. A non-owner row whose
    key is in ``dropped`` (removed in an earlier round) never returns. Returns
    ``(rows, substitutions)``.
    """
    from scarecrow.entity_reconcile import reconcile_task_names

    auto = [row for row in rows if row["source"] != "reviewed"]
    result = reconcile_task_names(
        [task_line(row) for row in auto], roster=roster, notes=notes, body=body
    )
    from scarecrow.rich_transcript.review_items import without_identity

    fixed = iter(result.tasks)
    settled: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["source"] != "reviewed":
            fixed_line = next(fixed)
            if fixed_line != task_line(row):
                row = {**without_identity(row), **task_row(fixed_line, row["source"])}
            if row_key(row) in dropped:
                continue
        kept = settled.setdefault(row_key(row), row)
        if kept is not row:
            settled[row_key(row)] = kept = without_identity(kept)
            if kept["owner"] is None and kept["source"] != "reviewed":
                kept["owner"] = row["owner"]
    return list(settled.values()), [dict(item) for item in result.substitutions]
